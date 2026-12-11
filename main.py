from fastapi import FastAPI, Request, Header, HTTPException, BackgroundTasks, UploadFile, File, Form, APIRouter
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse, FileResponse, Response, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
import os
import json
from urllib.parse import quote
import copy
import logging
import hashlib
import uuid
from typing import Optional, List, Dict, Any, Union
from pathlib import Path
from types import SimpleNamespace
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
import glob
import subprocess
import tempfile
import zipfile
import shutil
import traceback
import yt_dlp
from docx import Document
from docx.shared import Inches
from docx.image.exceptions import UnrecognizedImageError
from docx.oxml import OxmlElement
from reportlab.lib.pagesizes import letter
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.lib.utils import simpleSplit
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Image as PdfImage, ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer
from youtube_transcript_api import YouTubeTranscriptApi
import re
import math
import time
import html
from collections import Counter
from PIL import Image as PillowImage, UnidentifiedImageError
from dotenv import load_dotenv
from export_jobs import ExportJobStore, export_workspace, cleanup_export_workspace
import library
import chapter_projects
from starlette.background import BackgroundTask
from ffmpeg_tools import media_executable
from caption_exports import validate_captions, render_captioned_video, video_duration, caption_text, caption_filename, validate_caption_style, render_caption_preview, render_selectable_captions
from vtt_translation import parse_vtt, translate_vtt_batch, MAX_FILE_BYTES, MAX_BATCH_BYTES, MAX_FILES, TRANSLATION_MODELS

from project_paths import STATIC_DIR, VIDEO_DIR, TRANSCRIPTS_DIR, SCENES_DIR, THUMBNAILS_DIR, FULLSIZE_IMAGES_DIR, SUMMARIES_DIR, EXPORTS_DIR, DETECTIONS_DIR, OCR_RESULTS_DIR, ensure_app_directories

# Import processing modules
from processors.video_processor import VideoProcessor
from processors.scene_processor import SceneProcessor
from processors.ocr_processor import OCRProcessor
from processors.transcript_processor import TranscriptProcessor, get_huggingface_token, SPEAKER_MODES
from cloud_transcribe import cloud_provider_status, recommended_transcription_model
from transcribe import get_whisper_device_config
from processors.embedding_processor import EmbeddingProcessor
from processors.summary_processor import SummaryProcessor
from processors import transcript_versions
from content_edits import router as content_edits_router
from chapter_projects import router as chapter_projects_router, save_video_metadata
from library_search import router as library_search_router
import content_edits
from content_languages import localized_scenes, scene_title
import video_summary
import lecture_db
import batch_uploads
from content_history import router as content_history_router, ContentHistoryMiddleware
from fusion import (
    FusionValidationError,
    MAX_DOCUMENT_BYTES,
    LOCAL_MODEL_DEFAULT,
    ensure_local_model_available,
    run_local_fusion,
)
from resource_finder import ResourceFinderError, find_resources, get_page
from tutor import TutorError, answer_question
import mindmap

load_dotenv()

# Initialize FastAPI app
@asynccontextmanager
async def lifespan(app):
    instructor_lms.init_db()
    lecture_db.ensure_tables(instructor_lms.DB_PATH)
    transcript_processor.restore_interrupted_speaker_jobs()
    yield


app = FastAPI(lifespan=lifespan)
from quiz_routes import router as quiz_router
app.include_router(quiz_router)
from notes_routes import router as notes_router
app.include_router(notes_router)
from study_features_routes import router as study_features_router
app.include_router(study_features_router)
app.include_router(content_edits_router)
app.include_router(chapter_projects_router)
app.include_router(library.router)
app.include_router(library_search_router)
app.include_router(content_history_router)
app.add_middleware(ContentHistoryMiddleware)
from instructor_lms import router as instructor_lms_router
import instructor_lms
app.include_router(instructor_lms_router)
app.include_router(lecture_db.router)
app.include_router(batch_uploads.router)

ensure_app_directories()

@app.middleware("http")
async def protect_lms_video_resources(request: Request, call_next):
    """Apply LMS enrollment checks to existing media and analysis URLs."""
    parts = request.url.path.strip("/").split("/")
    job_stores = {
        "export_jobs": globals().get("export_jobs"),
        "chapter_project_jobs": chapter_projects.jobs,
        "chapter_video_jobs": chapter_projects.video_jobs,
    }
    if len(parts) >= 2 and parts[0] in job_stores and job_stores[parts[0]]:
        try:
            job = job_stores[parts[0]].read(parts[1])
        except (ValueError, FileNotFoundError):
            job = None
        if job and job.get("video_id") and not instructor_lms.legacy_video_access_allowed(
            request, job["video_id"],
        ):
            return JSONResponse({"detail": "This lecture is not available to your account."}, status_code=403)
    return await instructor_lms.protect_lms_video_resources(request, call_next)

@app.middleware("http")
async def disable_frontend_cache(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response

@app.get("/yolo_status")
async def yolo_status():
    """Return the current availability of the YOLO model."""
    try:
        OCRProcessor.initialize_models()

        loaded = OCRProcessor.yolo_model is not None

        return JSONResponse({
            "loaded": loaded,
            "error": None if loaded else "YOLOv8 model not loaded"
        })

    except Exception as e:
        return JSONResponse({
            "loaded": False,
            "error": str(e)
        })

@app.get("/runtime_status")
async def runtime_status():
    """Report the compute device used by Whisper and available CUDA GPU."""
    summary_processor._refresh_clients()
    default_chain = summary_processor._translation_chain()
    translation_status = {
        "translation_default_provider": (
            {"gemini": "Gemini", "groq": "Groq", "openai": "OpenAI",
             "libretranslate": "LibreTranslate", "microsoft": "Microsoft Translator"}[default_chain[0][0]]
            if default_chain else None
        ),
        "translation_default_model": default_chain[0][1] if default_chain else None,
        "translation_models": summary_processor.translation_models(),
        "ai_fallback_chain": [f"{provider}:{model}" for provider, model in default_chain],
        "gemini_configured": bool(summary_processor.model),
        "openai_configured": bool(summary_processor.openai_client),
        "groq_configured": bool(summary_processor.groq_client),
        "huggingface_token_configured": bool(get_huggingface_token()),
        "speaker_modes": list(SPEAKER_MODES),
        "transcription_providers": cloud_provider_status(),
    }
    try:
        import torch

        cuda_available = bool(torch.cuda.is_available())
        gpu_name = torch.cuda.get_device_name(0) if cuda_available else None
        device_warnings = []
        whisper_device, whisper_compute_type = get_whisper_device_config(
            on_step=device_warnings.append
        )
        return JSONResponse({
            "cuda_available": cuda_available,
            "gpu_name": gpu_name,
            "cuda_version": torch.version.cuda,
            "whisper_device": whisper_device,
            "whisper_compute_type": whisper_compute_type,
            "whisper_device_warning": device_warnings[0] if device_warnings else None,
            "colab_gpu": os.getenv("COLAB_GPU") or None,
            "recommended_transcription_model": recommended_transcription_model(whisper_device == "cuda"),
            **translation_status,
        })
    except Exception as error:
        return JSONResponse({
            "recommended_transcription_model": recommended_transcription_model(False),
            "cuda_available": False,
            "gpu_name": None,
            "cuda_version": None,
            "whisper_device": "cpu",
            "whisper_compute_type": "int8",
            "colab_gpu": os.getenv("COLAB_GPU") or None,
            "error": str(error),
            **translation_status,
        })


@app.get("/fusion_runtime_status")
async def fusion_runtime_status():
    """Return the fusion runtime configuration and readiness (local Ollama, optional Groq fallback)."""
    cloud_available = bool(os.getenv("GROQ_API_KEY"))
    try:
        status = ensure_local_model_available(LOCAL_MODEL_DEFAULT, require_running=True)
        return JSONResponse({
            "runtime": status["runtime"],
            "model": status["model"],
            "ready": True,
            "note": "Local inference is used first. Cloud fallback only runs if you opt in and the local model is unavailable.",
            "cloud_fallback_allowed": cloud_available,
        })
    except Exception as error:
        return JSONResponse({
            "runtime": "Ollama",
            "model": LOCAL_MODEL_DEFAULT,
            "ready": False,
            "error": str(error),
            "note": "Install Ollama and pull the local model, or enable cloud fallback (needs GROQ_API_KEY).",
            "cloud_fallback_allowed": cloud_available,
        }, status_code=503)


@app.post("/fusion_jobs")
async def start_fusion_job(
    files: list[UploadFile] = File(default=[]),
    video_sources: str = Form(""),
    model: str = Form(LOCAL_MODEL_DEFAULT),
    allow_cloud_fallback: bool = Form(False),
):
    """Create a fusion export; Groq is used only when the user opts in and Ollama is unavailable."""
    try:
        videos = [item.strip() for item in str(video_sources).split(",") if item.strip()]
        # UploadFile.read is async, so read the bytes here and hand plain objects to the sync fusion code.
        uploads = []
        for file in files:
            if file.filename:
                content = await file.read()
                uploads.append(SimpleNamespace(filename=file.filename, read=lambda data=content: data))
        job_id = uuid.uuid4().hex
        output_dir = EXPORTS_DIR / "fusion" / job_id
        output_dir.mkdir(parents=True, exist_ok=True)
        result = await asyncio.to_thread(
            run_local_fusion, video_sources=videos, uploaded_files=uploads, model_name=model, output_dir=output_dir,
            allow_cloud_fallback=allow_cloud_fallback,
        )
        return JSONResponse({
            "job_id": job_id,
            "status": "complete",
            "title": result["title"],
            "pptx_url": f"/fusion_jobs/{job_id}/download/pptx",
            "pdf_url": f"/fusion_jobs/{job_id}/download/pdf",
            "relationships": result["relationships"],
            "source_count": len(result["sources"]),
            "local_model": result["local_model"],
            "used_cloud_fallback": result.get("used_cloud_fallback", False),
        })
    except FusionValidationError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    finally:
        for file in files:
            await file.close()


@app.get("/fusion_jobs/{job_id}/download/{kind}")
async def download_fusion_artifact(job_id: str, kind: str):
    if not re.fullmatch(r"[0-9a-f]{32}", job_id) or kind not in {"pptx", "pdf"}:
        raise HTTPException(status_code=404, detail="Fusion export not found.")
    matches = sorted((EXPORTS_DIR / "fusion" / job_id).glob(f"*.{kind}"))
    if not matches:
        raise HTTPException(status_code=404, detail="Fusion export not found.")
    return FileResponse(matches[0], filename=f"lecture_fusion.{kind}")


@app.post("/resource_finder/search")
async def search_learning_resources(
    topic: str = Form(""),
    file: Optional[UploadFile] = File(default=None),
    types: List[str] = Form(default=[]),
    use_llm: bool = Form(True),
    allow_cloud_fallback: bool = Form(False),
):
    try:
        filename = file.filename if file and file.filename else ""
        data = await file.read(MAX_DOCUMENT_BYTES + 1) if file else None
        record = await asyncio.to_thread(
            find_resources,
            topic=topic,
            filename=filename,
            data=data,
            types=types,
            use_llm=use_llm,
            allow_cloud_fallback=allow_cloud_fallback,
        )
        return JSONResponse(get_page(record["search_id"]))
    except ResourceFinderError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    finally:
        if file:
            await file.close()


@app.get("/resource_finder/{search_id}")
async def get_learning_resources(
    search_id: str,
    offset: int = 0,
    resource_type: str = "",
    platform: str = "",
    difficulty: str = "",
    language: str = "",
):
    filters = {
        key: value for key, value in {
            "type": resource_type,
            "platform": platform,
            "difficulty": difficulty,
            "language": language,
        }.items() if value
    }
    try:
        return JSONResponse(get_page(search_id, filters=filters, offset=offset))
    except ResourceFinderError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.post("/ai_tutor")
async def ai_tutor(request: Request):
    """Provide a lecture-grounded AI tutor response that keeps lecture evidence separate from external context."""
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON body required for AI tutor requests.")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="AI tutor payload must be an object.")
    video_id = str(payload.get("video_id") or "")
    question = str(payload.get("question") or "").strip()
    session_id = str(payload.get("session_id") or "default")
    allow_fallback = bool(payload.get("allow_cloud_fallback", False))
    try:
        result = answer_question(
            video_id,
            question,
            session_id=session_id,
            allow_cloud_fallback=allow_fallback,
        )
    except TutorError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return JSONResponse(result)


@app.get("/mindmap/{video_id}")
async def get_mindmap(video_id: str):
    try:
        cached = mindmap.load_cached(video_id)
    except TutorError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    if not cached:
        raise HTTPException(status_code=404, detail="No concept map has been generated for this lecture yet.")
    return JSONResponse(cached)


@app.post("/mindmap/{video_id}/generate")
async def generate_mindmap(video_id: str, request: Request):
    """Build a transcript-grounded concept map; cloud models are used only with explicit consent."""
    try:
        options = await request.json()
    except Exception:
        options = {}
    if not isinstance(options, dict):
        options = {}
    try:
        result = await asyncio.to_thread(
            mindmap.generate_mindmap,
            video_id,
            use_llm=bool(options.get("use_llm", True)),
            allow_cloud_fallback=bool(options.get("allow_cloud_fallback", False)),
        )
    except TutorError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    return JSONResponse(result)


# Mount static directory
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))

# Initialize processors
video_processor = VideoProcessor()
scene_processor = SceneProcessor()
transcript_processor = TranscriptProcessor()
embedding_processor = EmbeddingProcessor()
summary_processor = SummaryProcessor()
app.state.summary_processor = summary_processor

def parse_uploaded_transcript(text, suffix):
    if suffix == ".json":
        data = json.loads(text)
        return data if isinstance(data, list) else data.get("segments", [])
    lines = text.replace("\r\n", "\n").split("\n")
    result = []
    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if "-->" in line:
            start = line.split("-->")[0].strip().replace(",", ".")
            parts = start.split(":")
            seconds = sum(float(value) * (60 ** position) for position, value in enumerate(reversed(parts)))
            index += 1
            text_lines = []
            while index < len(lines) and lines[index].strip():
                text_lines.append(lines[index].strip())
                index += 1
            if text_lines:
                result.append({"start": seconds, "duration": 0, "text": " ".join(text_lines)})
        elif line and not line.isdigit():
            result.append({"start": result[-1]["start"] + 1 if result else 0, "duration": 0, "text": line})
        index += 1
    return result

def detect_transcript_language(transcript):
    sample = " ".join(item.get("text", "") for item in transcript[:30])
    if re.search(r"[\u0600-\u06ff]", sample):
        return "ar"
    words = set(re.findall(r"[A-Za-zÀ-ÿ]+", sample.lower()))
    if words & {"der", "die", "das", "und", "ist"}:
        return "de"
    if words & {"jest", "nie", "oraz", "dla"}:
        return "pl"
    return "en"

def build_outline_points(transcript, max_points=4):
    """Select concise, timestamped key points for the Word outline."""
    candidates = []
    for item in transcript:
        text = " ".join(str(item.get("text", "")).split())
        if not text:
            continue
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            sentence = sentence.strip()
            words = re.findall(r"[A-Za-zÀ-ÿ\u0600-\u06ff]{3,}", sentence.lower())
            if sentence and words:
                title_words = sentence.split()[:6]
                candidates.append({
                    "start": float(item.get("start", 0)),
                    "text": sentence,
                    "title": " ".join(title_words).rstrip(".,;:!?") or "Key point",
                    "words": words,
                })
    if not candidates:
        return []
    frequencies = Counter(
        word for candidate in candidates for word in candidate["words"]
    )
    for candidate in candidates:
        candidate["score"] = sum(
            frequencies[word] for word in set(candidate["words"])
        ) / max(1, len(candidate["words"]))
    selected = sorted(
        candidates,
        key=lambda candidate: (-candidate["score"], candidate["start"]),
    )[:max_points]
    return sorted(selected, key=lambda candidate: candidate["start"])

@app.post("/upload_transcript/{video_id}")
async def upload_transcript(video_id: str, transcript: UploadFile = File(...)):
    text = (await transcript.read()).decode("utf-8-sig")
    transcript_data = parse_uploaded_transcript(text, Path(transcript.filename or "").suffix.lower())
    if not transcript_data:
        raise HTTPException(status_code=400, detail="No transcript segments found")
    transcript_versions.sync_existing(video_id)
    output_path = TRANSCRIPTS_DIR / f"{video_id}_uploaded.json"
    output_path.write_text(json.dumps(transcript_data, ensure_ascii=False), encoding="utf-8")
    transcript_versions.save_version(video_id, "transcript", transcript_data, source="uploaded")
    return {"success": True, "transcript": transcript_data, "source_language": detect_transcript_language(transcript_data)}

translation_progress = {}


@app.get("/translation_progress/{video_id}/{target}")
async def get_translation_progress(video_id: str, target: str):
    return translation_progress.get(f"{video_id}:{target}") or {"status": "idle"}


@app.post("/translate_transcript/{video_id}")
async def translate_transcript(video_id: str, request: Request):
    data = await request.json()
    transcript = data.get("transcript", [])
    target = data.get("target_language")
    requested_model = data.get("model") or None
    allow_fallback = data.get("allow_fallback", True)
    if target not in {"de", "en", "ar", "pl"}:
        raise HTTPException(status_code=400, detail="Unsupported translation language")
    if (requested_model or "") not in TRANSLATION_MODELS:
        raise HTTPException(status_code=400, detail="Unsupported translation model")
    if not isinstance(allow_fallback, bool) or (not allow_fallback and not requested_model):
        raise HTTPException(status_code=400, detail="Choose a model when automatic fallback is disabled")
    if (
        not isinstance(transcript, list)
        or not transcript
        or any(not isinstance(item, dict) for item in transcript)
    ):
        raise HTTPException(status_code=400, detail="No transcript segments were provided")

    chapters = []
    summary_path = SUMMARIES_DIR / f"{video_id}.json"
    if summary_path.is_file():
        try:
            chapters = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise HTTPException(
                status_code=500,
                detail=f"Could not read chapter summary: {error}",
            )
        if not isinstance(chapters, list):
            chapters = []
        if chapters and isinstance(chapters[0], list):
            chapters = [
                chapter
                for chapter_group in chapters
                if isinstance(chapter_group, list)
                for chapter in chapter_group
            ]
    chapter_fields = []
    for chapter_index, chapter in enumerate(chapters):
        if not isinstance(chapter, dict):
            continue
        for field in ("title", "summary"):
            if str(chapter.get(field) or "").strip():
                chapter_fields.append((chapter_index, None, field, str(chapter[field])))
        for section_index, section in enumerate(chapter.get("sections") or []):
            if not isinstance(section, dict):
                continue
            for field in ("title", "point"):
                if str(section.get(field) or "").strip():
                    chapter_fields.append((chapter_index, section_index, field, str(section[field])))
    chapter_segments = [
        {"start": index, "duration": 0, "text": text}
        for index, (_, _, _, text) in enumerate(chapter_fields)
    ]
    progress_key = f"{video_id}:{target}"
    if translation_progress.get(progress_key, {}).get("status") == "running":
        raise HTTPException(status_code=409, detail="Translation to this language is already running.")
    translation_progress[progress_key] = {
        "status": "running",
        "completed_segments": 0,
        "total_segments": len(transcript) + len(chapter_segments),
        "message": "Starting translation...",
        "updated_at": time.time(),
    }

    def on_progress(update):
        translation_progress[progress_key] = {
            **update, "status": "running", "updated_at": time.time(),
        }

    try:
        from translation_checkpoint import translate_with_resume
        translation = await translate_with_resume(
            summary_processor, [*transcript, *chapter_segments], target, requested_model,
            checkpoint_dir=EXPORTS_DIR / "translation-checkpoints", on_progress=on_progress,
            allow_fallback=allow_fallback,
        )
    except (RuntimeError, ValueError, asyncio.TimeoutError, json.JSONDecodeError) as error:
        translation_progress[progress_key] = {
            **translation_progress[progress_key],
            "status": "error", "message": str(error), "updated_at": time.time(),
        }
        raise HTTPException(status_code=502, detail=str(error)) from error
    except Exception as error:
        translation_progress[progress_key] = {
            **translation_progress[progress_key],
            "status": "error", "message": str(error), "updated_at": time.time(),
        }
        raise
    translation_progress[progress_key] = {
        "status": "complete",
        "completed_segments": len(translation["transcript"]),
        "total_segments": len(translation["transcript"]),
        "message": f"Translated with {translation['provider']} {translation['model']}",
        "elapsed_seconds": translation["elapsed_seconds"],
        "usage": translation.get("usage"),
        "updated_at": time.time(),
    }
    translated = translation["transcript"][:len(transcript)]
    translated_title_segments = translation["transcript"][len(transcript):]
    transcript_versions.sync_existing(video_id)
    (TRANSCRIPTS_DIR / f"{video_id}_translated_{target}.json").write_text(
        json.dumps(translated, ensure_ascii=False), encoding="utf-8"
    )
    text_by_index = {
        int(item.get("start", index)): str(item.get("text", "")).strip()
        for index, item in enumerate(translated_title_segments)
        if isinstance(item, dict) and str(item.get("text", "")).strip()
    }
    copies = json.loads(json.dumps(chapters, ensure_ascii=False))
    for index, (chapter_index, section_index, field, _) in enumerate(chapter_fields):
        if index in text_by_index:
            target_item = copies[chapter_index] if section_index is None else copies[chapter_index]["sections"][section_index]
            target_item[field] = text_by_index[index]
    translated_chapters = [chapter for chapter in copies if isinstance(chapter, dict)]
    if translated_chapters:
        (SUMMARIES_DIR / f"{video_id}_summary_{target}.json").write_text(
            json.dumps(translated_chapters, ensure_ascii=False), encoding="utf-8"
        )
    transcript_versions.save_version(
        video_id, "translation", translated, language=target,
        model=translation["model"], chapters=translated_chapters,
        based_on=transcript_versions.find_transcript_label(video_id, transcript),
    )
    # Keep showing this translation (transcript, timeline, and scene titles) after a reload.
    transcript_versions.set_active_source(video_id, "translation", language=target)
    return {
        "success": True,
        "transcript": translated,
        "chapters": translated_chapters,
        "language": target,
        "provider": translation["provider"],
        "model": translation["model"],
        "batch_count": translation["batch_count"],
        "elapsed_seconds": translation["elapsed_seconds"],
        "usage": translation.get("usage"),
        "resumed_segments": translation.get("resumed_segments", 0),
    }

@app.get("/transcript_versions/{video_id}")
async def get_transcript_versions(video_id: str):
    try:
        return {"versions": await asyncio.to_thread(transcript_versions.list_versions, video_id)}
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.post("/transcript_versions/{video_id}/{version_id}/activate")
async def activate_transcript_version(video_id: str, version_id: str):
    try:
        return await asyncio.to_thread(transcript_versions.activate_version, video_id, version_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail="Transcript version not found") from error
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.delete("/transcript_versions/{video_id}/{version_id}")
async def delete_transcript_version(video_id: str, version_id: str):
    try:
        await asyncio.to_thread(transcript_versions.delete_version, video_id, version_id)
    except KeyError as error:
        raise HTTPException(status_code=404, detail="Transcript version not found") from error
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    return {"success": True}

# Create thread pool for background tasks
executor = ThreadPoolExecutor(max_workers=2)

# Dictionary to store SSE clients by video_id
sse_clients = {}

async def send_sse_update(video_id, event_data):
    """Send an SSE update to all clients for a specific video.

    OCR runs in worker threads, so each queue is fed through its own event loop.
    """
    data_str = json.dumps(event_data)
    for queue, loop in list(sse_clients.get(video_id, [])):
        try:
            loop.call_soon_threadsafe(queue.put_nowait, data_str)
        except Exception as e:
            print(f"Error sending SSE update: {str(e)}")

# Initialize OCR processor with SSE update function
ocr_processor = OCRProcessor(send_sse_update=send_sse_update)

# Routes

@app.get("/", response_class=HTMLResponse)
async def root(request: Request):
    path = Path(__file__).resolve().parent / "templates" / "home.html"
    return HTMLResponse(path.read_text(encoding="utf-8"), headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
    })


def _authenticated_page(request: Request, template_name: str):
    """Render a signed-in page; visitors without a session are sent to the sign-in dialog and back."""
    try:
        instructor_lms.current_user(request)
    except HTTPException as error:
        if error.status_code == 401:
            return RedirectResponse(f"/?login=1&next={quote(request.url.path)}", status_code=303)
        raise
    response = templates.TemplateResponse(request=request, name=template_name)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.get("/workspace", response_class=HTMLResponse)
async def lecture_workspace(request: Request):
    return _authenticated_page(request, "index.html")


@app.get("/fusion", response_class=HTMLResponse)
async def fusion_workspace(request: Request):
    return _authenticated_page(request, "fusion.html")


@app.get("/resource-finder", response_class=HTMLResponse)
async def resource_finder_workspace(request: Request):
    return _authenticated_page(request, "resource_finder.html")


@app.post("/upload_video")
async def upload_video(background_tasks: BackgroundTasks, video: UploadFile = File(...)):
    temporary_path = None
    try:
        # Hash and persist the upload in chunks to avoid holding large videos in RAM.
        hasher = hashlib.sha256()
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(VIDEO_DIR),
            prefix=".upload-",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            while True:
                chunk = await video.read(1024 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                temporary_file.write(chunk)

        video_hash = hasher.hexdigest()
        video_path = str(VIDEO_DIR / f"{video_hash}.mp4")
        save_video_metadata(video_hash, {"filename": video.filename or f"{video_hash}.mp4"})

        # Check if video exists
        if os.path.exists(video_path):
            print("Video exists: ", os.path.exists(video_path))
            return await video_processor.handle_existing_video(video_hash, video_path, background_tasks)

        # Move the completed upload into its content-addressed location.
        os.replace(str(temporary_path), video_path)
        temporary_path = None

        return await video_processor.process_new_video(video_hash, video_path, background_tasks)

    except Exception as e:
        return JSONResponse({"success": False, "error": str(e)})
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()

@app.get("/uploaded_videos")
async def uploaded_videos(request: Request):
    metadata_path = VIDEO_DIR / "metadata.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.exists() else {}
    except (OSError, json.JSONDecodeError):
        metadata = {}
    videos = []
    variations = {}
    for job in export_jobs.list():
        if (job["status"] == "complete" and job["title"].startswith("Captioned video - ")
                and job.get("filename", "").lower().endswith(".mp4")):
            try:
                export_jobs.file(job["id"], job["download_file"])
            except FileNotFoundError:
                continue
            variations.setdefault(job["video_id"], []).append({
                "id": job["id"], "filename": job["filename"],
            })
    for video_path in sorted(VIDEO_DIR.glob("*"), key=lambda path: path.stat().st_mtime, reverse=True):
        if (
            not video_path.is_file()
            or video_path.name == "metadata.json"
            or video_path.name.endswith("_video_quality.json")
            or video_path.suffix == ".pending"
        ):
            continue
        if not instructor_lms.legacy_video_access_allowed(request, video_path.stem):
            continue
        videos.append({
            "video_id": video_path.stem,
            "filename": metadata.get(video_path.stem, {}).get("filename", video_path.name),
            "size_bytes": video_path.stat().st_size,
            "modified_at": video_path.stat().st_mtime,
            "caption_variations": variations.get(video_path.stem, []),
        })
    return {"success": True, "videos": videos}

@app.get("/uploaded_videos/{video_id}")
async def load_uploaded_video(video_id: str, background_tasks: BackgroundTasks):
    video_path = video_processor.get_video_path(video_id)
    if not video_path:
        raise HTTPException(status_code=404, detail="Uploaded video not found")
    return await video_processor.handle_existing_video(video_id, video_path, background_tasks)

@app.get("/video/{video_id}")
async def stream_video(video_id: str, range: Optional[str] = Header(None)):
    try:
        video_path = video_processor.get_video_path(video_id)
        if not video_path:
            raise HTTPException(status_code=404, detail="Video not found")
        return await video_processor.stream_video(video_path, range)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/scenes/{video_id}")
async def get_scenes(video_id: str):
    return await scene_processor.get_scenes(video_id)

@app.get("/scene_history/{video_id}")
async def scene_history(video_id: str):
    from processors.scene_history import list_sets
    try:
        return {"sets": await asyncio.to_thread(list_sets, video_id)}
    except (OSError, ValueError, TypeError) as error:
        raise HTTPException(400, f"Could not load slide history: {error}") from error

@app.post("/detect_scenes/{video_id}")
async def detect_scenes(video_id: str, request: Request, background_tasks: BackgroundTasks):
    video_path = video_processor.get_video_path(video_id)
    if not video_path:
        raise HTTPException(status_code=404, detail="Video not found")
    data = await request.json()
    mode = data.get("mode", "content")
    try:
        options = {
            "adaptive_detail": str(data.get("adaptive_detail", "balanced")),
            "content_threshold": float(data.get("content_threshold", 27)),
            "minimum_slide_duration": float(data.get("minimum_slide_duration", 10)),
            "minimum_slide_duration_percent": (
                float(data["minimum_slide_duration_percent"])
                if data.get("minimum_slide_duration_percent") is not None else None
            ),
            "maximum_slides_per_hour": int(data.get("maximum_slides_per_hour", 60)),
            "merge_similar_slides": bool(data.get("merge_similar_slides", True)),
            "preserve_slide_replacements": data.get("preserve_slide_replacements", True),
            "include_chapter_boundaries": bool(data.get("include_chapter_boundaries", True)),
            "screenshot_height": int(data.get("screenshot_height", 720)),
        }
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid scene detection options")
    if mode not in {"adaptive", "content", "chapters"}:
        raise HTTPException(status_code=400, detail="Invalid scene detection mode")
    if type(options["preserve_slide_replacements"]) is not bool:
        raise HTTPException(status_code=400, detail="Preserve slide replacements must be true or false")
    if options["adaptive_detail"] not in {"fewer", "balanced", "more"}:
        raise HTTPException(status_code=400, detail="Invalid adaptive detail level")
    if not 10 <= options["content_threshold"] <= 60:
        raise HTTPException(status_code=400, detail="Content-cut threshold must be between 10 and 60")
    if options["minimum_slide_duration_percent"] is not None:
        if options["minimum_slide_duration_percent"] not in {0, 0.25, 0.5, 1, 2}:
            raise HTTPException(status_code=400, detail="Invalid minimum slide duration percentage")
    elif options["minimum_slide_duration"] not in {5, 10, 20, 30}:
        raise HTTPException(status_code=400, detail="Invalid minimum slide duration")
    if options["maximum_slides_per_hour"] not in {0, 40, 60, 90}:
        raise HTTPException(status_code=400, detail="Invalid maximum slides per hour")
    if options["screenshot_height"] not in {480, 720, 1080}:
        raise HTTPException(status_code=400, detail="Invalid screenshot quality")
    print(f"Starting scene detection for {video_id}: mode={mode}, options={options}")
    await scene_processor.start_scene_detection(video_id, video_path, background_tasks, mode, options)
    return JSONResponse({"success": True, "message": "Scene detection started"})

@app.get("/scene_detections/{video_id}/{scene_index}")
async def get_scene_detections(video_id: str, scene_index: int):
    return await scene_processor.get_scene_detections(video_id, scene_index)

@app.get("/thumbnails/{video_id}/{filename}")
async def get_thumbnail(video_id: str, filename: str):
    base_dir = THUMBNAILS_DIR.resolve()
    thumbnail_path = (base_dir / video_id / filename).resolve()
    if not thumbnail_path.is_relative_to(base_dir) or not thumbnail_path.is_file():
        raise HTTPException(status_code=404, detail="Thumbnail not found")
    return FileResponse(thumbnail_path)

@app.get("/fullsize_images/{video_id}/{filename}")
async def get_fullsize_image(video_id: str, filename: str):
    base_dir = FULLSIZE_IMAGES_DIR.resolve()
    image_path = (base_dir / video_id / filename).resolve()
    if not image_path.is_relative_to(base_dir) or not image_path.is_file():
        raise HTTPException(status_code=404, detail="Image not found")
    return FileResponse(image_path)

@app.get("/download_scene_screenshots/{video_id}")
async def download_scene_screenshots(video_id: str):
    scene_path = SCENES_DIR / f"{video_id}.json"
    if not scene_path.is_file():
        raise HTTPException(status_code=404, detail="Run slide detection before downloading screenshots")

    try:
        scenes = json.loads(scene_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=500, detail=f"Could not read detected slides: {error}")
    if not isinstance(scenes, list) or not scenes:
        raise HTTPException(status_code=400, detail="No detected slide screenshots are available")

    image_dir = FULLSIZE_IMAGES_DIR / video_id
    with tempfile.TemporaryDirectory(dir=EXPORTS_DIR) as temp_dir_name:
        temp_dir = Path(temp_dir_name)
        manifest = []
        image_count = 0
        for index, scene in enumerate(scenes):
            source = image_dir / f"{index}.jpg"
            if not source.is_file():
                continue
            filename = f"slide_{index + 1:03d}_{scene.get('timestamp', 'unknown').replace(':', '-')}.jpg"
            (temp_dir / filename).write_bytes(source.read_bytes())
            manifest.append({
                "slide": index + 1,
                "timestamp": scene.get("timestamp"),
                "time_seconds": scene.get("time_seconds"),
                "filename": filename
            })
            image_count += 1

        if not image_count:
            raise HTTPException(status_code=400, detail="Detected slides have no generated screenshots")

        (temp_dir / "screenshots.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        zip_path = EXPORTS_DIR / f"{video_id}_slide_screenshots.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
            for file_path in temp_dir.iterdir():
                archive.write(file_path, file_path.name)

    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=screenshot_archive_filename(video_id)
    )

# Slide downloads are independent of chapter clip/transcript export jobs.
@app.get("/download_slide/{video_id}/{scene_index}")
async def download_slide(video_id: str, scene_index: int):
    from slide_exports import SlideExportError, load_download_slides, slide_image_path, slide_filename
    try:
        scenes = load_download_slides(video_id, SCENES_DIR)
        source = slide_image_path(video_id, scene_index, scenes, FULLSIZE_IMAGES_DIR)
        filename = slide_filename(scene_index, scenes[scene_index])
    except SlideExportError as error:
        raise HTTPException(status_code=error.status_code, detail=error.detail) from error
    return FileResponse(source, media_type="image/jpeg", filename=filename)


@app.post("/download_slides/{video_id}")
async def download_selected_slides(video_id: str, request: Request):
    from slide_exports import SlideExportError, build_slide_archive
    try:
        data = await request.json()
        if not isinstance(data, dict):
            raise SlideExportError(400, "Invalid slide selection")
        archive = await asyncio.to_thread(
            build_slide_archive, video_id, data.get("indices"), SCENES_DIR, FULLSIZE_IMAGES_DIR,
        )
    except (json.JSONDecodeError, UnicodeDecodeError) as error:
        raise HTTPException(status_code=400, detail="Invalid slide selection") from error
    except SlideExportError as error:
        raise HTTPException(status_code=error.status_code, detail=error.detail) from error
    return StreamingResponse(
        iter([archive.getvalue()]), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{screenshot_archive_filename(video_id)}"'},
    )


@app.get("/download_slide_text_docx/{video_id}")
async def download_slide_text_docx(video_id: str, transcript_language: str = "", chapter_language: str | None = None):
    from slide_exports import SlideExportError, build_slide_text_document
    try:
        document = await asyncio.to_thread(
            build_slide_text_document, video_id, SCENES_DIR, FULLSIZE_IMAGES_DIR, SUMMARIES_DIR,
            transcript_language=transcript_language if chapter_language is None else chapter_language,
        )
    except SlideExportError as error:
        raise HTTPException(status_code=error.status_code, detail=error.detail) from error
    return StreamingResponse(
        iter([document.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{video_id}_slide_text.docx"'},
    )


@app.get("/ocr_text/{video_id}")
async def get_ocr_text(video_id: str):
    return await ocr_processor.get_ocr_text(video_id)


def build_slides_pdf(video_id, destination):
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.utils import ImageReader

    image_dir = (FULLSIZE_IMAGES_DIR / video_id).resolve()
    if image_dir.parent != FULLSIZE_IMAGES_DIR.resolve():
        raise HTTPException(status_code=400, detail="Invalid video ID")
    scene_path = SCENES_DIR / f"{video_id}.json"
    if not scene_path.is_file():
        raise HTTPException(status_code=404, detail="Detect slides before exporting a slides PDF")
    scenes = json.loads(scene_path.read_text(encoding="utf-8"))
    if not isinstance(scenes, list) or not scenes:
        raise HTTPException(status_code=400, detail="No detected slides are available")
    images = [image_dir / f"{index}.jpg" for index in range(len(scenes))]
    missing = [index + 1 for index, image in enumerate(images) if not image.is_file()]
    if missing:
        raise HTTPException(status_code=409, detail=f"Missing screenshots for slides {missing}. Run slide detection again.")
    pdf = Canvas(str(destination))
    pdf.setTitle("Detected slides")
    for image in images:
        reader = ImageReader(str(image))
        width, height = reader.getSize()
        pdf.setPageSize((width, height))
        pdf.drawImage(str(image), 0, 0, width=width, height=height)
        pdf.showPage()
    pdf.save()


@app.get("/download_slides_pdf/{video_id}")
async def download_slides_pdf(video_id: str):
    workspace = Path(tempfile.mkdtemp(prefix="lecture-slides-pdf-"))
    try:
        destination = workspace / "slides.pdf"
        await asyncio.to_thread(build_slides_pdf, video_id, destination)
    except HTTPException:
        cleanup_export_workspace(workspace)
        raise
    except (OSError, ValueError, UnidentifiedImageError) as error:
        cleanup_export_workspace(workspace)
        raise HTTPException(status_code=500, detail=f"Could not create slides PDF: {error}")
    return FileResponse(
        destination, media_type="application/pdf", filename="slides.pdf",
        background=BackgroundTask(cleanup_export_workspace, workspace),
    )

@app.post("/stop_ocr/{video_id}")
async def stop_ocr(video_id: str):
    return await ocr_processor.stop_ocr(video_id)

@app.post("/start_ocr/{video_id}")
async def start_ocr(video_id: str):
    return await ocr_processor.start_ocr(video_id)

@app.post("/process_surya_ocr/{video_id}")
async def process_surya_ocr(video_id: str):
    return await ocr_processor.process_surya_ocr(video_id)

@app.post("/set_ocr_preference")
async def set_ocr_preference(request: Request):
    data = await request.json()
    return await ocr_processor.set_preference(data.get("preference", "tesseract"))

@app.get("/get_ocr_preference")
def get_ocr_preference():
    return {"preference": ocr_processor.get_preference()}

@app.post("/set_transcript_preference")
async def set_transcript_preference(request: Request):
    data = await request.json()
    return await transcript_processor.set_preference(
        data.get("preference", "youtube")
    )

@app.get("/get_transcript_preference")
def get_transcript_preference():
    return {"preference": transcript_processor.get_preference()}

@app.get("/get_transcript/{video_id}/{source}")
async def get_transcript(video_id: str, source: str):
    return await transcript_processor.get_transcript(video_id, source)

@app.post("/generate_whisper_transcript/{video_id}")
async def generate_whisper_transcript(video_id: str, request: Request, background_tasks: BackgroundTasks):
    try:
        options = await request.json()
    except json.JSONDecodeError:
        options = {}
    return await transcript_processor.generate_whisper_transcript(
        video_id,
        background_tasks,
        bool(options.get("diarization", False)),
        bool(options.get("force", False)),
        str(options.get("model") or "") or None,
        str(options.get("prompt") or "").strip() or None,
        speakers_only=bool(options.get("speakers_only", False)),
        speaker_mode=options.get("speaker_mode", "fast"),
    )

@app.get("/whisper_transcript_status/{video_id}")
async def whisper_transcript_status(video_id: str):
    return await transcript_processor.get_whisper_status(video_id)

@app.post("/cancel_whisper_transcript/{video_id}")
async def cancel_whisper_transcript(video_id: str):
    return await transcript_processor.cancel_whisper_generation(video_id)

@app.get("/transcript_metadata/{video_id}")
async def transcript_metadata(video_id: str):
    return {"metadata": transcript_processor._public_whisper_metadata(video_id)}

@app.post("/speaker_names/{video_id}")
async def speaker_names(video_id: str, request: Request):
    data = await request.json()
    names = data.get("names")
    if not isinstance(names, dict):
        raise HTTPException(status_code=400, detail="Speaker names must be an object")
    return await transcript_processor.save_speaker_names(video_id, names)

@app.post("/compute_embeddings/{video_id}")
async def compute_embeddings_endpoint(video_id: str, background_tasks: BackgroundTasks):
    return await embedding_processor.compute_embeddings(video_id, background_tasks)

@app.get("/embeddings_status/{video_id}")
async def embeddings_status(video_id: str):
    return await embedding_processor.get_status(video_id)

@app.get("/get_transcript_ocr_relationships/{video_id}")
async def get_transcript_ocr_relationships(video_id: str):
    return await embedding_processor.get_relationships(video_id)

@app.get("/find_ocr_for_transcript/{video_id}/{transcript_index}")
async def get_ocr_for_transcript(video_id: str, transcript_index: int):
    return await embedding_processor.find_ocr_for_transcript(video_id, transcript_index)

@app.get("/find_transcript_for_ocr/{video_id}/{scene_index}")
async def get_transcript_for_ocr(video_id: str, scene_index: int, ocr_text: str):
    return await embedding_processor.find_transcript_for_ocr(video_id, scene_index, ocr_text)

@app.get("/find_scene_for_transcript/{video_id}/{transcript_index}")
async def get_scene_for_transcript(video_id: str, transcript_index: int):
    return await embedding_processor.find_scene_for_transcript(video_id, transcript_index)

# SSE routes and handlers
@app.get("/ocr_progress/{video_id}")
async def ocr_progress(video_id: str):
    async def event_generator():
        if video_id not in sse_clients:
            sse_clients[video_id] = []
        
        queue = asyncio.Queue()
        client = (queue, asyncio.get_running_loop())
        sse_clients[video_id].append(client)
        
        try:
            await queue.put(json.dumps({
                "event": "connected",
                "data": {"message": "SSE connection established"}
            }))
            
            while True:
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {data}\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if video_id in sse_clients and client in sse_clients[video_id]:
                sse_clients[video_id].remove(client)
                if not sse_clients[video_id]:
                    del sse_clients[video_id]
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )

def extract_video_id(url):
    """Extract video ID from YouTube URL."""
    pattern = r'(?:v=|\/)([0-9A-Za-z_-]{11}).*'
    match = re.search(pattern, url)
    return match.group(1) if match else None

def _move_moov_atom_to_front(video_path: Path) -> None:
    """Remux an mp4 in place so its moov atom is at the front (faststart).

    yt-dlp's ffmpeg merge does not add ``+faststart`` by default. Without it, a
    merged mp4 can store its moov atom at the end of the file, so a browser's
    <video> element must fetch close to the end of the file before it can read
    metadata. On a slow connection that routinely exceeded the frontend's
    video-preview timeout even though the download itself had succeeded.
    """
    try:
        ffmpeg = media_executable("ffmpeg")
    except RuntimeError as error:
        print(f"faststart remux skipped: {error}")
        return
    temp_path = video_path.with_name(f"{video_path.stem}.faststart{video_path.suffix}")
    try:
        result = subprocess.run(
            [
                ffmpeg, "-y", "-loglevel", "error",
                "-i", str(video_path),
                "-c", "copy", "-movflags", "+faststart",
                str(temp_path),
            ],
            capture_output=True,
            timeout=300,
        )
        if result.returncode == 0 and temp_path.is_file() and temp_path.stat().st_size > 0:
            temp_path.replace(video_path)
        else:
            print(f"faststart remux skipped for {video_path.name}: {result.stderr.decode('utf-8', 'ignore')[:500]}")
    except Exception as error:
        print(f"faststart remux failed for {video_path.name}: {error}")
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _download_youtube_video_sync(video_id: str, quality: int) -> None:
    """Blocking yt-dlp download and faststart remux, run off the event loop."""
    ydl_opts = {
        'format': (
            f'bestvideo[height<={quality}][vcodec^=vp9]+bestaudio/'
            f'bestvideo[height<={quality}]+bestaudio/best[height<={quality}]'
        ),
        'outtmpl': str(VIDEO_DIR / f'{video_id}.%(ext)s'),
        'merge_output_format': 'mp4',
    }
    cookies_file = os.getenv("YTDLP_COOKIES_FILE")
    if cookies_file:
        cookies_path = Path(cookies_file).expanduser().resolve()
        if not cookies_path.is_file():
            raise RuntimeError(
                f"YTDLP_COOKIES_FILE does not exist: {cookies_path}"
            )
        ydl_opts["cookiefile"] = str(cookies_path)
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        try:
            ydl.download([f'https://www.youtube.com/watch?v={video_id}'])
        except yt_dlp.utils.DownloadError as error:
            error_text = str(error)
            if "Sign in to confirm you're not a bot" in error_text:
                raise RuntimeError(
                    "YouTube requires authentication for this download. "
                    "Export YouTube cookies in Netscape format, upload the "
                    "cookie file to Colab, and set YTDLP_COOKIES_FILE to its path."
                ) from error
            raise

    merged_path = VIDEO_DIR / f"{video_id}.mp4"
    if merged_path.is_file():
        _move_moov_atom_to_front(merged_path)
        (VIDEO_DIR / f"{video_id}_video_quality.json").write_text(
            json.dumps({"height": quality}), encoding="utf-8"
        )


@app.get("/download/{video_id}")
@app.post("/download/{video_id}")
async def download_video(video_id: str, background_tasks: BackgroundTasks, quality: int = 480):
    try:
        if quality not in {480, 720}:
            raise HTTPException(status_code=400, detail="Video quality must be 480 or 720")
        video_path = str(VIDEO_DIR / f"{video_id}.mp4")
        quality_path = VIDEO_DIR / f"{video_id}_video_quality.json"
        stored_quality = None
        if quality_path.exists():
            try:
                stored_quality = int(json.loads(quality_path.read_text(encoding="utf-8")).get("height", 0))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                stored_quality = None
        existing_video_files = [
            Path(path) for path in glob.glob(str(VIDEO_DIR / f"{video_id}.*"))
            if not path.endswith("_video_quality.json")
        ]
        if existing_video_files and stored_quality and stored_quality < quality:
            for existing_path in existing_video_files:
                existing_path.unlink()
            existing_video_files = []
        if not existing_video_files:
            # Downloading (network I/O) and remuxing (CPU) are blocking calls.
            # Run them in a worker thread so the event loop stays free to serve
            # other requests -- including the browser's request for this
            # video's own preview once this response is sent.
            await asyncio.to_thread(_download_youtube_video_sync, video_id, quality)

        downloaded_files = os.listdir(VIDEO_DIR)
        for file in downloaded_files:
            if file.startswith(video_id) and not file.endswith("_video_quality.json"):
                video_path = str(VIDEO_DIR / file)
                break

        whisper_transcript_path = str(TRANSCRIPTS_DIR / f"{video_id}_whisper.json")
        has_whisper_transcript = os.path.exists(whisper_transcript_path)

        # Restore whichever transcript/translation the user was last viewing so a
        # reload (or re-selecting this video) doesn't silently revert the language.
        active_source = transcript_versions.get_active_source(video_id)
        active_language = None
        transcript_source = "whisper"
        active_transcript_path = whisper_transcript_path
        if active_source.get("kind") == "translation":
            language = active_source.get("language")
            candidate_path = TRANSCRIPTS_DIR / f"{video_id}_translated_{language}.json"
            if language and candidate_path.exists():
                active_transcript_path = str(candidate_path)
                active_language = language
                transcript_source = "translation"
        elif active_source.get("source") == "uploaded":
            candidate_path = TRANSCRIPTS_DIR / f"{video_id}_uploaded.json"
            if candidate_path.exists():
                active_transcript_path = str(candidate_path)
                transcript_source = "uploaded"

        scenes_path = str(SCENES_DIR / f"{video_id}.json")
        has_scenes = False
        if os.path.exists(scenes_path):
            try:
                with open(scenes_path, 'r', encoding='utf-8') as file:
                    has_scenes = bool(json.load(file))
            except (OSError, json.JSONDecodeError):
                has_scenes = False
        
        # Load existing scenes if available
        existing_scenes = []
        if has_scenes:
            try:
                with open(scenes_path, 'r') as f:
                    existing_scenes = json.load(f)
            except Exception as e:
                print(f"Error loading existing scenes: {e}")
        
        # Check if transcript is being generated
        progress_file = str(TRANSCRIPTS_DIR / f"{video_id}_whisper_progress.txt")
        transcript_in_progress = os.path.exists(progress_file)
        
        # Load existing transcript if available (the active translation/upload, if any)
        transcript_to_use = None
        if has_whisper_transcript:
            try:
                with open(active_transcript_path, 'r') as f:
                    transcript_to_use = json.load(f)
            except Exception as e:
                print(f"Error loading existing transcript: {e}")
                active_language = None
                transcript_source = "whisper"
        
        # Try to get YouTube transcript if Whisper transcript is not available
        has_youtube_transcript = False
        if not transcript_to_use and not transcript_in_progress:
            try:
                youtube_transcript = await asyncio.to_thread(
                    YouTubeTranscriptApi.get_transcript, video_id, languages=['en']
                )
                if youtube_transcript:
                    transcript_to_use = youtube_transcript
                    has_youtube_transcript = True
                    with open(str(TRANSCRIPTS_DIR / f"{video_id}_youtube.json"), 'w') as f:
                        json.dump(youtube_transcript, f)
            except Exception as e:
                print(f"Error getting YouTube transcript: {e}")
        
        # Start missing processing tasks
        if not has_whisper_transcript and not transcript_in_progress:
            await transcript_processor.start_whisper_generation(video_id, video_path, background_tasks)
            transcript_in_progress = True
        
        return JSONResponse({
            "success": True,
            "video_url": f"/video/{video_id}",
            "video_id": video_id,
            "transcript": transcript_to_use,
            "has_youtube_transcript": has_youtube_transcript,
            "has_whisper_transcript": has_whisper_transcript,
            "transcript_in_progress": transcript_in_progress,
            "scenes": existing_scenes,
            "is_duplicate": os.path.exists(video_path),
            "transcript_source": transcript_source,
            "active_language": active_language
        })
            
    except Exception as e:
        return JSONResponse({
            "success": False,
            "error": str(e)
        })

@app.post("/process_youtube")
async def process_youtube(request: Request, background_tasks: BackgroundTasks):
    try:
        data = await request.json()
        url = data.get("url")
        if not url:
            return JSONResponse({
                "success": False,
                "error": "No URL provided"
            })
        
        video_id = extract_video_id(url)
        if not video_id:
            return JSONResponse({
                "success": False,
                "error": "Invalid YouTube URL"
            })
        
        return await download_video(video_id, background_tasks)
        
    except Exception as e:
        return JSONResponse({
            "success": False,
            "error": str(e)
        })

summary_generation_tasks = {}


@app.post("/cancel_summary/{video_id}")
async def cancel_summary(video_id: str):
    task = summary_generation_tasks.get(video_id)
    if task is None or task.done():
        return {"success": False, "error": "No active chapter generation for this video."}
    task.cancel()
    return {"success": True}


@app.post("/generate_summary")
async def generate_summary(request: Request):
    task = None
    video_id = None
    try:
        data = await request.json()
        transcript = data.get("transcript", [])
        video_id = data.get("video_id")
        if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
            raise ValueError("Invalid video ID.")
        if video_id in summary_generation_tasks:
            raise ValueError("Chapter generation is already running for this video.")
        task = asyncio.current_task()
        summary_generation_tasks[video_id] = task
        basis = data.get("basis", "topics")
        consider_slides = data.get("consider_slides", False)
        slide_boundary_scope = data.get("slide_boundary_scope", "none")
        if slide_boundary_scope not in ("none", "chapters", "sections", "both"):
            raise ValueError("Invalid slide boundary scope.")
        if basis == "speakers" and slide_boundary_scope != "none":
            raise ValueError("Speaker-only chapters use exact speaker turns, not slide boundaries.")
        if basis == "timestamps" and slide_boundary_scope in ("chapters", "both"):
            raise ValueError("Exact chapter timestamps cannot use slide chapter boundaries. Select section boundaries only.")
        if data.get("structure", "sections") == "flat" and slide_boundary_scope in ("sections", "both"):
            raise ValueError("Choose chapters with sections to use slide section boundaries.")
        if type(consider_slides) is not bool:
            raise ValueError("Consider slides must be true or false.")
        slide_starts = None
        timestamp_options = {}
        if basis == "timestamps":
            source = chapter_projects._media_source(video_id, {})
            timestamp_options = {"cut_points": data.get("cut_points"),
                                 "video_duration_seconds": await video_duration(source)}
        if (consider_slides and basis == "topics") or slide_boundary_scope != "none":
            if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", video_id):
                raise ValueError("Invalid video ID.")
            scenes_path = SCENES_DIR / f"{video_id}.json"
            if not scenes_path.is_file():
                raise ValueError("Detect slides first, or turn off Consider detected slide changes in Chapter options.")
            scenes = json.loads(scenes_path.read_text(encoding="utf-8"))
            slide_starts = sorted({float(scene["time_seconds"]) for scene in scenes})
            if not slide_starts or any(not math.isfinite(start) or start < 0 for start in slide_starts):
                raise ValueError("No valid detected slides are available. Detect slides again or turn off slide-aware generation.")
        boundary_slides = slide_starts if slide_boundary_scope != "none" else None
        if not consider_slides or basis != "topics":
            slide_starts = None
        return await summary_processor.generate_summary(
            transcript, video_id, data.get("model"), data.get("language", "transcript"),
            structure=data.get("structure", "sections"), detail=data.get("detail", "balanced"),
            instructions=str(data.get("instructions") or ""),
            transcript_language=data.get("transcript_language", ""),
            passes=data.get("passes", "one"),
            slide_starts=slide_starts,
            basis=basis,
            boundary_slide_starts=boundary_slides,
            slide_boundary_scope=slide_boundary_scope,
            flag_transcript_gaps=data.get("flag_transcript_gaps", False),
            transcript_gap_seconds=data.get("transcript_gap_seconds", 10),
            **timestamp_options,
        )
    except asyncio.CancelledError:
        return JSONResponse({"success": False, "cancelled": True,
                             "error": "Chapter generation stopped. Existing chapters were preserved."})
    except Exception as e:
        return JSONResponse({
            "success": False,
            "error": str(e)
        })
    finally:
        if task is not None and summary_generation_tasks.get(video_id) is task:
            summary_generation_tasks.pop(video_id, None)


@app.post("/video_summary/{video_id}/load")
async def load_video_summary(video_id: str, data: dict):
    path, _, _ = video_summary.summary_context(video_id, data)
    return video_summary.load_summary(path)


@app.post("/video_summary/{video_id}/generate")
async def generate_video_summary(video_id: str, data: dict):
    path, transcript, language = video_summary.summary_context(video_id, data)
    try:
        result = await summary_processor.generate_video_summary(transcript, data.get("model"), language)
        video_summary.save_summary(path, result)
        return {"success": True, **result}
    except Exception as error:
        logging.exception("Whole-video summary failed for %s", video_id)
        raise HTTPException(502, f"Could not generate the video summary: {error}") from error


@app.get("/summary/{video_id}")
async def get_summary(video_id: str, language: str = ""):
    return await summary_processor.get_summary(video_id, language)


@app.post("/chapter_tools/{video_id}")
async def chapter_tools(video_id: str, request: Request):
    data = await request.json()
    kind = data.get("kind")
    operation = data.get("operation")
    if kind not in ("chapters", "slides") or operation not in ("enhance", "translate", "review", "auto_highlight", "clear_skips"):
        raise HTTPException(400, "Invalid content action.")
    language = data.get("language", "")
    selected_language = data.get("transcript_language", "")
    source = data.get("source", "whisper")
    version_id = data.get("version_id", "")
    with content_edits._lock:
        original, context = content_edits._snapshot(
            video_id, kind, language, source, version_id, selected_language,
        )
        revision = content_edits._revision(original)
        target = language if operation in ("enhance", "review", "auto_highlight", "clear_skips") else data.get("target_language")
        if target == "transcript":
            transcript = context[1] if context else content_edits._snapshot(
                video_id, "transcript", selected_language, source, version_id, selected_language,
            )[0]
            target = selected_language or detect_transcript_language(transcript)
        if target not in ("", "en", "de", "ar", "pl") or (operation == "translate" and not target):
            raise HTTPException(400, "Choose a supported target language.")
        target_path = SUMMARIES_DIR / (f"{video_id}_summary_{target}.json" if target else f"{video_id}.json")
        target_revision = content_edits._revision(content_edits._read(target_path, None))
    if not original:
        raise HTTPException(400, "Load saved content before using this action.")
    try:
        if operation == "clear_skips":
            if kind != "chapters":
                raise HTTPException(400, "Clearing skips applies to chapters and sections.")
            content = summary_processor.clear_highlight_skips(original)
            content = [{**chapter, "user_edited": True} for chapter in content]
        elif operation in ("enhance", "review", "auto_highlight"):
            if kind != "chapters":
                raise HTTPException(400, "Enhancement applies to chapters and sections.")
            summary_processor._refresh_clients()
            chain = summary_processor._provider_chain(data.get("model"), prefer_groq=True)
            if not chain:
                raise HTTPException(400, summary_processor._no_provider_message())
            provider, model = chain[0]
            if operation == "review":
                content = await summary_processor.review_disruptions(original, context[1], provider, model)
            elif operation == "auto_highlight":
                mode = data.get("mode", "moderate")
                content = await summary_processor.auto_highlight_chapters(
                    original, context[1], provider, model, mode=mode
                )
            else:
                content = await summary_processor.enhance_chapters(
                    original, provider, model,
                    summary_processor._chapter_settings("sections", data.get("detail", "balanced"), data.get("instructions", "")),
                    summary_processor._summary_language_instruction(language or selected_language or "transcript"),
                )
                content = await summary_processor._verify_chapter_boundaries(content, context[1], provider, model)
                content = await summary_processor._verify_section_boundaries(content, context[1], provider, model)
            content = [{**chapter, "user_edited": True} for chapter in content]
        else:
            content = copy.deepcopy(original)
            fields = []
            if kind == "chapters":
                for chapter in content:
                    for item, names in [(chapter, ("title", "summary")), *[
                        (section, ("title", "point")) for section in chapter.get("sections") or []
                    ]]:
                        for name in names:
                            if isinstance(item.get(name), str) and item[name].strip():
                                fields.append((item, name, item[name]))
            else:
                chapter_language = data.get("chapter_language", language)
                if chapter_language not in ("", "en", "de", "ar", "pl"):
                    raise HTTPException(400, "Invalid chapter language.")
                chapter_path = SUMMARIES_DIR / (
                    f"{video_id}_summary_{chapter_language}.json" if chapter_language else f"{video_id}.json"
                )
                chapters = content_edits._read(chapter_path, [])
                if not chapters and chapter_language:
                    chapters = content_edits._read(SUMMARIES_DIR / f"{video_id}.json", [])
                for scene in content:
                    title = scene_title(scene, language)
                    if not title:
                        seconds = float(scene["time_seconds"] if "time_seconds" in scene
                                        else parse_chapter_timestamp(scene["timestamp"]))
                        matching = [chapter for chapter in chapters if parse_chapter_timestamp(chapter["timestamp"]) <= seconds]
                        if matching:
                            chapter = matching[-1]
                            sections = [section for section in chapter.get("sections") or []
                                        if parse_chapter_timestamp(section["timestamp"]) <= seconds]
                            title = (sections[-1] if sections else chapter)["title"]
                    if title:
                        fields.append((scene, "title", title))
            if not fields:
                raise HTTPException(400, "There are no saved or topic-derived titles to translate.")
            result = await summary_processor.translate_transcript([
                {"start": index, "duration": 1, "text": text} for index, (_, _, text) in enumerate(fields)
            ], target, data.get("model"))
            translated = result["transcript"]
            if len(translated) != len(fields):
                raise ValueError("Translation did not return every title and section.")
            for (item, name, _), translated_item in zip(fields, translated):
                text = translated_item.get("text")
                if not isinstance(text, str) or not text.strip():
                    raise ValueError("Translation returned an empty title or section.")
                if kind == "slides":
                    item["title_translations"] = {**(item.get("title_translations") or {}), target: text.strip()}
                else:
                    item[name] = text.strip()
            if kind == "chapters":
                content = [{**chapter, "user_edited": True} for chapter in content]
        with content_edits._lock:
            latest, _ = content_edits._snapshot(video_id, kind, language, source, version_id, selected_language)
            if content_edits._revision(latest) != revision:
                raise HTTPException(409, "Content changed while processing. Reopen it and try again.")
            if kind == "chapters":
                if content_edits._revision(content_edits._read(target_path, None)) != target_revision:
                    raise HTTPException(409, "The target-language chapters changed while processing. Try again.")
                entry, transcript, _ = context
                content_edits.persist_chapters(
                    video_id, content, (entry, transcript, target_path), target, selected_language, source,
                )
            else:
                transcript_versions._write_json(SCENES_DIR / f"{video_id}.json", content)
        stats = summary_processor.highlight_stats(content, context[1]) if kind == "chapters" and context and context[1] else None
        return {"success": True, "content": content, "language": target, "highlight_stats": stats}
    except HTTPException:
        raise
    except Exception as error:
        logging.exception("Content action %s failed for %s", operation, video_id)
        raise HTTPException(502, f"Could not {operation} {kind}: {error}") from error

def ascii_filename(text: str) -> str:
    import unicodedata
    text = str(text or "")
    for source, target in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("Ä", "Ae"), ("Ö", "Oe"), ("Ü", "Ue"), ("ß", "ss")):
        text = text.replace(source, target)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("._-")[:80]


def screenshot_archive_filename(video_id: str) -> str:
    metadata_path = VIDEO_DIR / "metadata.json"
    try:
        metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.is_file() else {}
    except (OSError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=500, detail="Could not read the original video filename.") from error
    if not isinstance(metadata, dict) or not isinstance(metadata.get(video_id, {}), dict):
        raise HTTPException(status_code=500, detail="Invalid saved video filename metadata.")
    filename = metadata.get(video_id, {}).get("filename") or "lecture"
    if not isinstance(filename, str):
        raise HTTPException(status_code=500, detail="Invalid saved video filename.")
    return f"{ascii_filename(Path(filename).stem) or 'lecture'}_screenshots.zip"


@app.post("/export_suggestions/{video_id}")
async def post_export_suggestions(video_id: str, request: Request):
    """Suggest a short title for the chapters currently shown (in their language)."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    chapters = data.get("chapters") if isinstance(data, dict) else None
    return await build_export_suggestions(video_id, chapters if isinstance(chapters, list) else None)


@app.get("/export_suggestions/{video_id}")
async def get_export_suggestions(video_id: str):
    return await build_export_suggestions(video_id)


async def build_export_suggestions(video_id: str, chapters=None):
    metadata_path = VIDEO_DIR / "metadata.json"
    source_title = video_id
    if metadata_path.is_file():
        try:
            metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            source_title = Path(
                metadata.get(video_id, {}).get("filename", source_title)
            ).stem or source_title
        except (OSError, json.JSONDecodeError):
            pass

    title_suggestion = source_title
    summary_path = SUMMARIES_DIR / f"{video_id}.json"
    if chapters is None and summary_path.is_file():
        try:
            chapters = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            chapters = None
    ai_suggestion = None
    if chapters:
        try:
            ai_suggestion = await summary_processor.suggest_title(chapters, video_id, source_title)
        except Exception as error:
            print(f"AI title suggestion failed: {error}")
    if ai_suggestion:
        title_suggestion = ai_suggestion["title"]
    elif chapters:
        try:
            title_suggestion = next(
                (
                    str(chapter.get("title", "")).strip()
                    for chapter in chapters
                    if isinstance(chapter, dict)
                    and str(chapter.get("title", "")).strip()
                    and not str(chapter.get("title", "")).lower().startswith(("part ", "chapter "))
                ),
                source_title,
            )
        except (TypeError, AttributeError):
            pass

    filename_suggestion = (
        (ai_suggestion or {}).get("filename") or ascii_filename(title_suggestion) or f"video_{video_id}"
    )
    return {
        "title_suggestion": title_suggestion,
        "filename_suggestion": filename_suggestion,
        "source_filename": source_title,
    }

def parse_chapter_timestamp(timestamp: str) -> float:
    parts = [float(part) for part in timestamp.split(":")]
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    raise ValueError(f"Invalid chapter timestamp: {timestamp}")

def format_chapter_timestamp(seconds: float) -> str:
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def chapter_boundaries_from_topics(chapters):
    boundaries = []
    for index, chapter in enumerate(chapters):
        if not isinstance(chapter, dict) or "timestamp" not in chapter:
            continue
        boundary = {"timestamp": str(chapter["timestamp"]), "title": str(chapter.get("title", f"Chapter {index + 1}"))}
        if chapter.get("timestamp_edited"):
            boundary["timestamp_edited"] = True
        if chapter.get("user_edited"):
            boundary["user_edited"] = True
        if str(chapter.get("summary") or "").strip():
            boundary["summary"] = str(chapter["summary"]).strip()
        if isinstance(chapter.get("sections"), list):
            boundary["sections"] = [
                section for section in chapter["sections"]
                if isinstance(section, dict) and section.get("timestamp") is not None
            ]
        boundaries.append(boundary)
    return boundaries


def saved_section_points(chapter):
    """Turn sections saved with generated chapters into export key points."""
    points = []
    for section in chapter.get("sections") or []:
        title = str(section.get("title") or "").strip() if chapter.get("user_edited") else clean_outline_title(section.get("title"))
        text = str(section.get("point") or "").strip() if chapter.get("user_edited") else strip_narration(section.get("point"))
        if not title or (not text and not chapter.get("user_edited")):
            return []
        try:
            start = parse_chapter_timestamp(str(section["timestamp"]))
        except (KeyError, TypeError, ValueError):
            return []
        if chapter["end"] is not None and start >= chapter["end"]:
            continue
        points.append({"start": max(start, chapter["start"]), "title": title, "text": text,
                       **({"timestamp_edited": True} if section.get("timestamp_edited") else {})})
    return sorted(points, key=lambda point: point["start"])


def scene_slide_text(scene):
    """Return the OCR text of one slide as ordered, de-duplicated lines."""
    blocks = []
    detections = (scene.get("yolo_detections") or {})
    if detections.get("success", False):
        for detection in detections.get("detections", []):
            text = str(detection.get("ocr_text") or "").strip()
            if text:
                blocks.append((detection.get("bbox") or [], text))
    surya = scene.get("surya_ocr") or {}
    if surya.get("success", True):
        for result in surya.get("results", []):
            text = str(result.get("text") or "").strip()
            if text and not result.get("matched", False):
                blocks.append((result.get("bbox") or [], text))

    def reading_order(block):
        box = block[0]
        return (float(box[1]), float(box[0])) if len(box) >= 2 else (float("inf"), 0.0)

    lines, seen = [], set()
    for _, text in sorted(blocks, key=reading_order):
        for line in text.splitlines():
            line = " ".join(line.split()).lstrip("\u2022\u25aa\u25cf\u25e6\u2013\u2014-*\u00b7o ").strip()
            key = line.casefold()
            if sum(character.isalnum() for character in line) < 2 or key in seen:
                continue
            seen.add(key)
            lines.append(line)
    return lines


def chapter_slide_content(chapter, scene_chapters):
    """Slides visible during a chapter, including the one already on screen at its start."""
    end = chapter.get("end")
    starts = [export_slide_start(scene) for scene in scene_chapters]
    selected = [
        index for index, start in enumerate(starts)
        if chapter["start"] - 1 < start and (end is None or start < end)
    ]
    earlier = [index for index, start in enumerate(starts) if start <= chapter["start"] - 1]
    if earlier and (not selected or starts[selected[0]] > chapter["start"] + 1):
        selected.insert(0, earlier[-1])
    return [
        {
            "number": scene_chapters[index]["image_index"] + 1,
            "start": starts[index],
            "lines": scene_chapters[index].get("slide_text", []),
        }
        for index in selected if scene_chapters[index].get("slide_text")
    ]


def chapter_boundaries_from_scenes(scenes):
    return [
        {
            "timestamp": str(scene["timestamp"]),
            "time_seconds": float(scene.get("time_seconds", parse_chapter_timestamp(str(scene["timestamp"])))),
            "title": str(scene.get("title") or f"Slide change {index + 1}"),
            "title_edited": bool(scene.get("title_edited")),
            "image_index": index,
            "slide_text": scene_slide_text(scene),
        }
        for index, scene in enumerate(scenes)
        if isinstance(scene, dict) and "timestamp" in scene
    ]

def export_slide_start(scene):
    return float(scene.get("time_seconds", parse_chapter_timestamp(scene["timestamp"])))


def concise_export_title(title, limit=36):
    text = " ".join(str(title).split())
    if len(text) <= limit:
        return text
    prefix = text[:limit - 3]
    return (prefix.rsplit(" ", 1)[0] if " " in prefix else prefix) + "..."


def export_thumbnail(image, title, label=""):
    full_title = html.escape(title, quote=True)
    short_title = html.escape(concise_export_title(title))
    return (
        f'<figure class="export-thumbnail"><a href="{html.escape(image, quote=True)}" '
        f'target="_blank" rel="noopener" title="Enlarge: {full_title}">'
        f'<img src="{html.escape(image, quote=True)}" alt="{full_title}" loading="lazy"></a>'
        f'<figcaption title="{full_title}">{html.escape(label)}{short_title}</figcaption></figure>'
    )


def prepare_export_image(video_id, video_path, timestamp, scenes, destination, cache, step):
    key = round(timestamp * 1000)
    source = cache.get(key)
    if source is None:
        # Reuse the detected slide that is on screen at this time instead of
        # decoding a new frame from the video.
        shown = [scene for scene in scenes if export_slide_start(scene) <= timestamp + 0.5]
        matching = max(shown, key=export_slide_start) if shown else None
        if matching is not None:
            saved = FULLSIZE_IMAGES_DIR / video_id / f"{matching['image_index']}.jpg"
            if saved.is_file():
                source = saved
    if source is not None:
        step(f"Reusing detected slide image for {format_chapter_timestamp(timestamp)}")
        shutil.copy2(source, destination)
    else:
        step(f"Extracting missing export image at {format_chapter_timestamp(timestamp)}")
        subprocess.run([
            media_executable("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
            "-ss", str(timestamp), "-i", str(video_path),
            "-frames:v", "1", str(destination),
        ], check=True)
    cache[key] = destination


def combine_chapter_boundaries(topic_chapters, scene_chapters):
    boundaries = {}
    for chapter in topic_chapters + scene_chapters:
        seconds = parse_chapter_timestamp(chapter["timestamp"])
        existing = boundaries.get(seconds)
        if existing is None or existing.startswith("Slide change"):
            boundaries[seconds] = chapter["title"]
    return [
        {"timestamp": format_chapter_timestamp(seconds), "title": title}
        for seconds, title in sorted(boundaries.items())
    ]

def export_sentences(transcript):
    """Join caption fragments; punctuation or a speech pause closes an utterance."""
    sentences, words = [], []
    ordered = sorted(transcript, key=lambda item: float(item.get("start", 0)))
    previous_end, previous_speaker = None, None
    for index, item in enumerate(ordered):
        tokens = str(item.get("text", "")).split()
        start = float(item.get("start", 0))
        duration = float(item.get("duration", 0) or 0)
        explicit_end = float(item.get("end", start + duration) or start + duration)
        if duration <= 0 and explicit_end > start:
            duration = explicit_end - start
        speaker = item.get("speaker")
        # Whisper sometimes emits unpunctuated phrases. A real pause (not an
        # arbitrary caption boundary) or speaker turn is a safe utterance break.
        if words and (
            (previous_end is not None and start - previous_end >= 1.2)
            or (speaker and previous_speaker and speaker != previous_speaker)
        ):
            sentences.append({
                "start": words[0][1], "text": " ".join(word[0] for word in words),
                "speaker": words[0][2],
            })
            words = []
        previous_end = start + duration if duration > 0 else None
        previous_speaker = speaker
        if duration <= 0 and index + 1 < len(ordered):
            duration = max(0, float(ordered[index + 1].get("start", start)) - start)
        for offset, token in enumerate(tokens):
            words.append((token, start + duration * offset / len(tokens), item.get("speaker")))
            # Avoid decimal numbers and common abbreviations as sentence endings.
            abbreviation = token.lower().rstrip('"\'”)') in {
                "mr.", "mrs.", "ms.", "dr.", "prof.", "e.g.", "i.e.", "vs.", "etc.",
            }
            if re.search(r'[.!?。！？]["\'”’)\]]*$', token) and not abbreviation:
                sentences.append({
                    "start": words[0][1], "text": " ".join(word[0] for word in words),
                    "speaker": words[0][2],
                })
                words = []
    if words:
        sentences.append({
            "start": words[0][1], "text": " ".join(word[0] for word in words),
            "speaker": words[0][2],
        })
    return sentences


def align_export_chapters(chapters, sentences):
    """Move internal boundaries forward; never drop the opening transcript."""
    result = []
    for chapter in sorted(chapters, key=lambda item: parse_chapter_timestamp(item["timestamp"])):
        source_start = parse_chapter_timestamp(chapter["timestamp"])
        start = source_start if chapter.get("timestamp_edited") else 0 if not result else next(
            (item["start"] for item in sentences if item["start"] >= source_start), None
        )
        if start is None:
            if not sentences:
                start = source_start
            else:
                continue
        if result and start <= result[-1]["start"]:
            continue
        result.append({
            "index": len(result) + 1, "title": chapter["title"],
            "start": start, "source_start": source_start, "end": None,
            **{key: chapter[key] for key in (
                "summary", "sections", "user_edited", "title_edited", "timestamp_edited",
            ) if key in chapter},
        })
    for current, following in zip(result, result[1:]):
        current["end"] = following["start"]
    return result


def strip_narration(text):
    """Turn 'The lecture explains that X' into the direct statement 'X'."""
    narration = re.compile(
        r"^\s*(?:(?:in|throughout)\s+this\s+(?:part|chapter|section|segment|lecture|video|session|lesson)\s*,?\s*)?"
        r"(?:(?:the|this|our)\s+)?(?:lecture|lecturer|speaker|instructor|professor|presenter|teacher|"
        r"video|chapter|section|segment|session|lesson|course|talk|author|narrator|host)\s+"
        r"(?:also\s+|then\s+|further\s+|briefly\s+|first\s+|now\s+)?"
        r"(?:explains|points\s+out|notes|mentions|discusses|describes|says|states|emphasi[sz]es|highlights|"
        r"introduces|shows|demonstrates|covers|talks\s+about|stresses|reminds\s+(?:students|learners|the\s+audience|viewers)|"
        r"tells\s+(?:students|learners|the\s+audience|viewers)|clarifies|outlines|presents|reviews|walks\s+through|"
        r"illustrates|argues|suggests|notes|addresses|explores|focuses\s+on|begins\s+(?:by|with)|concludes\s+(?:by|with)|"
        r"goes\s+over|is\s+about|deals\s+with)\s*(?:that\s+)?",
        re.IGNORECASE,
    )
    learner = re.compile(
        r"^\s*(?:(?:in|throughout)\s+this\s+(?:part|chapter|section|segment|lecture|video|session|lesson)\s*,?\s*)?"
        r"(?:the\s+)?(?:learners?|students?|participants?|viewers?|audience|you|we)\s+"
        r"(?:will\s+|can\s+|are\s+going\s+to\s+|should\s+|get\s+to\s+)?(?:also\s+|then\s+|first\s+)?"
        r"(?:be\s+introduced\s+to|be\s+shown|learns?(?:\s+about)?|understands?|discovers?|explores?|"
        r"gets?\s+to\s+know|sees?|finds?\s+out(?:\s+about)?|are\s+introduced\s+to|is\s+introduced\s+to)\s*(?:that\s+)?",
        re.IGNORECASE,
    )
    text = " ".join(str(text or "").split())
    stripped = narration.sub("", text, count=1)
    if stripped == text:
        stripped = learner.sub("", text, count=1)
    if stripped == text or len(stripped.split()) < 2:
        return text
    return stripped[0].upper() + stripped[1:]


def clean_outline_title(title, limit=60):
    title = " ".join(str(title or "").split()).strip(" .,:;-–—\"'")
    title = re.sub(r"(?:\.\.\.|…)$", "", title).strip()
    if not title or len(title) > limit or title.lower() in {"key point", "important point", "topic", "summary"}:
        return ""
    return title


async def export_key_points(sentences, section_starts=None, extras=None):
    """Return (points, method, summary); chapter/section titles go into extras."""
    extras = extras if extras is not None else {}
    batches, batch, characters = [], [], 0
    for sentence in sentences:
        if batch and characters + len(sentence["text"]) > 10000:
            batches.append(batch)
            batch, characters = [], 0
        batch.append(sentence)
        characters += len(sentence["text"])
    if batch:
        batches.append(batch)
    if len(batches) <= 1:
        return await summarize_export_batch(sentences, section_starts, extras)
    points, summaries, source = [], [], ""
    section_titles = {}
    for batch in batches:
        batch_extras = {}
        batch_points, source, summary = await summarize_export_batch(batch, section_starts, batch_extras)
        points.extend(batch_points)
        section_titles.update(batch_extras.get("section_titles", {}))
        if summary:
            summaries.append({"start": batch[0]["start"], "text": summary})
    if summaries:
        _, _, summary = await export_key_points(summaries, None, extras)
    else:
        summary = None
    extras["section_titles"] = section_titles
    return sorted(points, key=lambda point: point["start"]), source, summary


async def summarize_export_batch(sentences, section_starts=None, extras=None):
    """Generate a chapter title, summary, key points and section titles in one request."""
    extras = extras if extras is not None else {}
    if not sentences:
        return [], "No spoken content", None
    summary_processor._refresh_clients()
    chain = summary_processor._provider_chain()
    if not chain:
        return (
            build_outline_points(sentences),
            "Extractive key sentences (AI not configured)",
            None,
        )
    failures = []
    prompt_sentences = [
        {"id": index, "text": sentence["text"]}
        for index, sentence in enumerate(sentences)
    ]
    section_ids = sorted({
        next((index for index, sentence in enumerate(sentences) if sentence["start"] >= start), len(sentences) - 1)
        for start in (section_starts or [])
        if sentences[0]["start"] <= start <= sentences[-1]["start"]
    })
    section_request = (
        " Also return section_titles: an object mapping each of these sentence ids "
        f"{json.dumps(section_ids)} (as strings) to a heading of 2 to 6 words for the section that starts there."
        if section_ids else ""
    )
    prompt = (
        "You are writing a course outline that helps learners study this lecture chapter. "
        "Write everything in the transcript's original language. Return a JSON object with: "
        "title (a clear chapter heading of 2 to 6 words, a specific topic noun phrase in title case, "
        "not a sentence, no trailing punctuation or ellipsis); "
        "summary (one or two concise sentences stating what the learner will learn); "
        "points (one per genuinely different subtopic, normally 1 to 4; use just one if the topic never changes). "
        "These points become navigation subsections, so do not split one discussion into individual sentences, "
        "examples, demonstration steps, questions or answers. Multiple related facts belong in one point. "
        "Each point must contain sentence_id (an input id), title (a specific topic noun phrase of at most "
        "5 words, not a sentence and not 'Key point'), and text (a concise complete sentence with terminal "
        "punctuation, grounded only in this transcript)."
        + section_request
        + " State the content directly. Never mention the lecture, speaker, instructor, video or chapter: "
        "write 'Gradient descent minimizes the loss.' instead of 'The lecture explains that gradient descent "
        "minimizes the loss.' or 'The speaker points out that...'. Do not invent facts. Input:\n"
        + json.dumps(prompt_sentences, ensure_ascii=False)
    )
    for provider, model in chain:
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(summary_processor._complete, provider, model, prompt, 0.2),
                timeout=90,
            )
            data = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip()))
            if not isinstance(data.get("summary"), str):
                raise ValueError("AI returned an invalid chapter summary")
            summary = strip_narration(data["summary"])
            if not summary:
                raise ValueError("AI returned no chapter summary")
            validated = []
            allowed = {item["id"] for item in prompt_sentences}
            for point in data.get("points", []):
                sentence_id = point.get("sentence_id")
                title, text = str(point.get("title", "")).strip(), str(point.get("text", "")).strip()
                if type(sentence_id) is not int or sentence_id not in allowed or not title or not text:
                    raise ValueError("AI returned invalid key points")
                if title.lower() in {"key point", "important point", "topic"}:
                    raise ValueError("AI returned generic key-point titles")
                if not re.search(r'[.!?。！？]["\'”’)\]]*$', text):
                    raise ValueError("AI returned an incomplete key-point sentence")
                validated.append({
                    "start": sentences[sentence_id]["start"], "title": title, "text": strip_narration(text),
                })
            if not validated:
                raise ValueError("AI returned no key points")
            chapter_title = clean_outline_title(data.get("title"))
            if chapter_title:
                extras["title"] = chapter_title
            section_titles = {}
            raw_sections = data.get("section_titles")
            if isinstance(raw_sections, dict):
                for key, value in raw_sections.items():
                    try:
                        sentence_id = int(key)
                    except (TypeError, ValueError):
                        continue
                    heading = clean_outline_title(value)
                    if sentence_id in allowed and heading:
                        section_titles[sentences[sentence_id]["start"]] = heading
            extras["section_titles"] = section_titles
            return (
                sorted(validated, key=lambda point: point["start"]),
                "AI-summarized key points",
                summary,
            )
        except Exception as error:
            failures.append(f"{provider} {model}: {error}")
    raise HTTPException(
        status_code=502,
        detail="Could not summarize export chapter: " + " | ".join(failures),
    )


def build_export_subparts(chapter, sentences, points, scenes, mode, section_titles=None):
    section_titles = section_titles or {}
    boundaries = {}
    for kind, entries in (
        ("point", points if mode in {"points", "both"} else []),
        ("slide", scenes if mode in {"slides", "both"} else []),
    ):
        for entry in entries:
            source_start = entry["start"] if kind == "point" else export_slide_start(entry)
            if source_start < chapter["start"] or (chapter["end"] is not None and source_start >= chapter["end"]):
                continue
            start = source_start if entry.get("timestamp_edited") else next(
                (item["start"] for item in sentences if item["start"] >= source_start), None,
            )
            if start is None or (chapter["end"] is not None and start >= chapter["end"]):
                # Still retain the slide event, even if it occurs during the last sentence.
                start = sentences[-1]["start"] if sentences else chapter["start"]
            item = boundaries.setdefault(start, {"start": start, "points": [], "slides": []})
            item["points" if kind == "point" else "slides"].append(entry)
    boundaries.setdefault(chapter["start"], {"start": chapter["start"], "points": [], "slides": []})
    subparts = [boundaries[start] for start in sorted(boundaries)]
    # Opening speech belongs to the first real topic, not an invented transcript heading.
    if (mode == "points" and len(subparts) > 1 and not subparts[0]["points"]
            and not section_titles.get(chapter["start"])
            and not any(point.get("timestamp_edited") for point in subparts[1]["points"])):
        opening = subparts.pop(0)
        subparts[0]["start"] = opening["start"]
    for index, subpart in enumerate(subparts):
        end = subparts[index + 1]["start"] if index + 1 < len(subparts) else chapter["end"]
        subpart["sentences"] = [
            item for item in sentences if item["start"] >= subpart["start"]
            and (end is None or item["start"] < end)
        ]
        subpart["title"] = (
            subpart["points"][0]["title"] if subpart["points"] else
            next((scene["title"] for scene in subpart["slides"] if scene.get("title_edited")), None)
            or section_titles.get(subpart["start"])
            or chapter["title"]
        )
    return subparts


def export_archive_paths(directory, flags):
    """Include chosen deliverables and referenced webpage assets, not working files."""
    webpage = flags["include_webpage"] or flags["include_scorm"]
    names = set()
    if webpage:
        names.add("index.html")
    if flags["include_scorm"]:
        names.update({"imsmanifest.xml", "scorm_api.js"})
    if flags["include_word"]:
        names.add("chapter_document.docx")
    if flags["include_pdf"]:
        names.add("chapter_document.pdf")
    if flags["include_outline"]:
        names.add("video_outline.docx")
    if flags["include_transcripts"]:
        names.update({"transcript_by_chapter.md", "chapters.json"})
    if flags.get("include_screenshot_transcript"):
        names.add("screenshots_transcript.html")
    return [
        path for path in directory.iterdir() if path.name in names
        or (path.suffix == ".jpg" and (flags["include_images"] or webpage))
        or (path.suffix == ".mp4" and (flags["include_clips"] or webpage or flags.get("include_section_clips")))
        or (path.suffix == ".txt" and flags["include_transcripts"])
    ]


def is_rtl_text(text, language=""):
    """True for right-to-left languages or text written mostly in Arabic/Hebrew script."""
    if str(language or "").split("-")[0].lower() in {"ar", "fa", "he", "ur"}:
        return True
    letters = [character for character in str(text or "") if character.isalpha()]
    if not letters:
        return False
    rtl_letters = sum(1 for character in letters if "\u0590" <= character <= "\u08ff" or "\ufb1d" <= character <= "\ufeff")
    return rtl_letters / len(letters) > 0.3


def make_word_rtl(document):
    """Mark every paragraph and run of a python-docx document as right-to-left."""
    from docx.oxml.ns import qn
    successors = (
        "w:adjustRightInd", "w:snapToGrid", "w:spacing", "w:ind", "w:contextualSpacing",
        "w:mirrorIndents", "w:suppressOverlap", "w:jc", "w:textDirection", "w:textAlignment",
        "w:textboxTightWrap", "w:outlineLvl", "w:divId", "w:cnfStyle", "w:rPr", "w:sectPr", "w:pPrChange",
    )
    for paragraph in document.element.body.iter(qn("w:p")):
        properties = paragraph.get_or_add_pPr()
        if properties.find(qn("w:bidi")) is None:
            properties.insert_element_before(OxmlElement("w:bidi"), *successors)
        for run in paragraph.iter(qn("w:r")):
            run_properties = run.get_or_add_rPr()
            if run_properties.find(qn("w:rtl")) is None:
                run_properties.get_or_add_rtl()


_pdf_rtl_support = None


def pdf_rtl_support():
    """Return (font name, reshape, get_display) for Arabic PDFs, or None when unavailable."""
    global _pdf_rtl_support
    cached = globals().get("_pdf_rtl_support")
    if cached is not None:
        return cached or None
    _pdf_rtl_support = False
    try:
        import arabic_reshaper
        from bidi.algorithm import get_display
    except ImportError:
        return None
    candidates = [os.environ.get("EXPORT_RTL_FONT", "")]
    windows_fonts = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    candidates += [str(windows_fonts / name) for name in ("arial.ttf", "tahoma.ttf", "segoeui.ttf")]
    candidates += [
        "/usr/share/fonts/truetype/noto/NotoNaskhArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSerif.ttf",
    ]
    try:
        import matplotlib
        candidates.append(str(Path(matplotlib.get_data_path()) / "fonts" / "ttf" / "DejaVuSans.ttf"))
    except ImportError:
        pass
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            try:
                pdfmetrics.registerFont(TTFont("ExportRTL", candidate))
            except Exception:
                continue
            _pdf_rtl_support = ("ExportRTL", arabic_reshaper.reshape, get_display)
            return _pdf_rtl_support
    return None


def create_combined_chapter_documents(
    chapters, chapter_files, pdf_path=None, docx_path=None,
    pdf_text=True, pdf_images=True, word_text=True, word_images=True,
    document_title="Lecture Chapters", document_subtitle=None, timestamp_mode="subpart", rtl=False,
):
    """Create title, screenshot, and transcript documents for all chapters."""
    if not pdf_path and not docx_path:
        return
    styles = getSampleStyleSheet()
    rtl_pdf = pdf_rtl_support() if rtl and pdf_path else None
    rtl_styles = {}

    def pdf_paragraph(text, style_name, label="", indent=0):
        text = str(text)
        if rtl_pdf is None:
            body = html.escape(text).replace("\n", "<br/>")
            return Paragraph((f"<b>{html.escape(label)}</b> " if label else "") + body, styles[style_name])
        # ReportLab has no bidi layout: wrap the shaped logical text first, then
        # reorder each line so wrapped Arabic lines keep their reading order.
        font_name, reshape, get_display = rtl_pdf
        if style_name not in rtl_styles:
            rtl_styles[style_name] = ParagraphStyle(
                f"{style_name}RTL", parent=styles[style_name], fontName=font_name, alignment=TA_RIGHT,
            )
        style = rtl_styles[style_name]
        width = letter[0] - 1.2 * inch - indent - 4
        lines = []
        for raw_line in ((f"{label} " if label else "") + text).split("\n"):
            shaped = reshape(raw_line)
            lines.extend(
                html.escape(get_display(line, base_dir="R"))
                for line in (simpleSplit(shaped, font_name, style.fontSize, width) or [""])
            )
        return Paragraph("<br/>".join(lines), style)

    pdf_story = [pdf_paragraph(document_title, "Title")] if pdf_path else None
    if pdf_story is not None and document_subtitle:
        pdf_story.append(pdf_paragraph(document_subtitle, "Italic"))
    word_document = Document() if docx_path else None
    if word_document:
        word_document.add_heading(document_title, level=0)
        if document_subtitle:
            word_document.add_paragraph(document_subtitle, style="Subtitle")

    for index, chapter in enumerate(chapters):
        files = chapter_files[index]
        title = str(chapter["title"])
        timestamp = format_chapter_timestamp(chapter["start"])
        transcript = files["transcript"].read_text(encoding="utf-8").strip()
        chapter_summary = chapter.get("summary")
        heading = f"Part {index + 1}: {title}"
        image_path = files["image"]
        try:
            with PillowImage.open(image_path) as image:
                image.verify()
            normalized_image_path = image_path.with_suffix(".png")
            with PillowImage.open(image_path) as image:
                image.convert("RGB").save(normalized_image_path, format="PNG")
            image_path = normalized_image_path
        except (FileNotFoundError, UnidentifiedImageError, OSError):
            image_path = None

        if pdf_story is not None:
            pdf_story.extend([
            pdf_paragraph(heading, "Heading1"),
            pdf_paragraph(f"Starts at {timestamp}", "Normal"),
            Spacer(1, 0.15 * inch),
            ])
            if pdf_text and chapter_summary:
                pdf_story.append(pdf_paragraph(chapter_summary, "BodyText", label="Summary:"))
                pdf_story.append(Spacer(1, 0.1 * inch))
            if pdf_text and files.get("slide_content"):
                pdf_story.append(pdf_paragraph("Slide content", "Heading2"))
                for slide in files["slide_content"]:
                    pdf_story.append(pdf_paragraph(
                        f"({format_chapter_timestamp(slide['start'])})", "Normal", label=f"Slide {slide['number']}",
                    ))
                    if rtl_pdf is not None:
                        pdf_story.extend(pdf_paragraph(f"? {line}", "BodyText") for line in slide["lines"])
                    else:
                        pdf_story.append(ListFlowable(
                            [ListItem(Paragraph(html.escape(line), styles["BodyText"])) for line in slide["lines"]],
                            bulletType="bullet", leftIndent=14,
                        ))
                pdf_story.append(Spacer(1, 0.1 * inch))
        if pdf_story is not None and pdf_images and image_path is not None:
            pdf_story.extend([
                PdfImage(str(image_path), width=6.5 * inch, height=3.65 * inch, kind="proportional"),
                Spacer(1, 0.15 * inch),
            ])
        if pdf_story is not None and pdf_text:
            for subpart_index, subpart in enumerate(files.get("subparts", []), start=1):
                if len(files.get("subparts", [])) > 1:
                    pdf_story.append(pdf_paragraph(
                        f"{index + 1}.{subpart_index} " + subpart["title"] + (
                            f" ({format_chapter_timestamp(subpart['start'])})" if timestamp_mode != "part" else ""
                        ),
                        "Heading2",
                    ))
                for scene in subpart["slides"]:
                    pdf_story.append(pdf_paragraph(
                        f"Slide at {format_chapter_timestamp(export_slide_start(scene))}", "Normal",
                    ))
                    if pdf_images and scene["image"].is_file():
                        pdf_story.append(PdfImage(str(scene["image"]), width=6.5 * inch,
                                                  height=3.65 * inch, kind="proportional"))
                for point in subpart["points"]:
                    pdf_story.append(pdf_paragraph(point["text"], "BodyText"))
                pdf_story.append(pdf_paragraph(subpart["transcript"], "BodyText"))
            if not files.get("subparts"):
                pdf_story.append(pdf_paragraph(
                    transcript or "No transcript available for this chapter.", "BodyText",
                ))
        if word_document:
            word_document.add_heading(heading, level=1)
            word_document.add_paragraph(f"Starts at {timestamp}")
            if word_text and chapter_summary:
                word_document.add_paragraph(f"Summary: {chapter_summary}")
            if word_text and files.get("slide_content"):
                add_word_slide_content(word_document, files["slide_content"], level=2)
        if word_document and word_images and image_path is not None:
            try:
                word_document.add_picture(str(image_path), width=Inches(6.5))
            except UnrecognizedImageError:
                pass
        if word_document and word_text:
            for subpart_index, subpart in enumerate(files.get("subparts", []), start=1):
                if len(files.get("subparts", [])) > 1:
                    word_document.add_heading(
                        f"{index + 1}.{subpart_index} " + subpart["title"] + (
                            f" ({format_chapter_timestamp(subpart['start'])})" if timestamp_mode != "part" else ""
                        ), level=2
                    )
                for scene in subpart["slides"]:
                    word_document.add_paragraph(
                        f"Slide at {format_chapter_timestamp(export_slide_start(scene))}"
                    )
                    if word_images and scene["image"].is_file():
                        try:
                            word_document.add_picture(str(scene["image"]), width=Inches(6.5))
                        except UnrecognizedImageError:
                            pass
                for point in subpart["points"]:
                    word_document.add_paragraph(point["text"], style="List Bullet")
                word_document.add_paragraph(subpart["transcript"] or "No spoken content.")
            if not files.get("subparts"):
                word_document.add_heading("Transcript", level=2)
                word_document.add_paragraph(transcript or "No transcript available for this chapter.")
    footnote = "Transcription model: faster-whisper turbo."
    if pdf_story is not None:
        pdf_story.extend([Spacer(1, 0.3 * inch), pdf_paragraph(footnote, "Italic")])
        SimpleDocTemplate(str(pdf_path), pagesize=letter, rightMargin=0.6 * inch,
                      leftMargin=0.6 * inch, topMargin=0.6 * inch,
                      bottomMargin=0.6 * inch).build(pdf_story)
    if word_document:
        word_document.add_paragraph(footnote, style="Caption")
        if rtl:
            make_word_rtl(word_document)
        word_document.save(str(docx_path))

def add_word_slide_content(document, slides, level):
    document.add_heading("Slide content", level=level)
    for slide in slides:
        document.add_paragraph().add_run(
            f"Slide {slide['number']} ({format_chapter_timestamp(slide['start'])})"
        ).bold = True
        for line in slide["lines"]:
            document.add_paragraph(line, style="List Bullet")


def collapse_word_heading(paragraph):
    paragraph_properties = paragraph._p.get_or_add_pPr()
    paragraph_properties.append(OxmlElement("w:collapsed"))

export_jobs = ExportJobStore(EXPORTS_DIR / "jobs")
library.stores = {"exports": export_jobs, "projects": chapter_projects.jobs, "chapter-videos": chapter_projects.video_jobs}
library.busy = lambda video_id: any(
    key.startswith(video_id + ":") and value.get("status") == "running"
    for key, value in translation_progress.items()
)


@app.post("/vtt_translation_jobs")
async def start_vtt_translation_job(
    files: list[UploadFile] = File(...), target_language: str = Form(...), model: str = Form(""),
    allow_fallback: bool = Form(True),
):
    try:
        if target_language not in {"en", "de", "ar", "pl"}:
            raise HTTPException(status_code=400, detail="Unsupported translation language")
        if model not in TRANSLATION_MODELS:
            raise HTTPException(status_code=400, detail="Unsupported translation model")
        if not allow_fallback and not model:
            raise HTTPException(status_code=400, detail="Choose a model when automatic fallback is disabled")
        if not 1 <= len(files) <= MAX_FILES:
            raise HTTPException(status_code=400, detail=f"Choose between 1 and {MAX_FILES} VTT files")
        parsed_files = []
        total = 0
        for file in files:
            filename = file.filename or ""
            if not filename.lower().endswith(".vtt"):
                raise HTTPException(status_code=400, detail="Only .vtt files are supported")
            content = await file.read(MAX_FILE_BYTES + 1)
            total += len(content)
            if len(content) > MAX_FILE_BYTES or total > MAX_BATCH_BYTES:
                raise HTTPException(status_code=413, detail="Limit: 5 MB per file and 20 MB per batch")
            try:
                parsed = parse_vtt(content)
            except (UnicodeDecodeError, ValueError) as error:
                raise HTTPException(status_code=400, detail=f"{filename}: {error}") from error
            parsed_files.append((filename, parsed))
        async def generate(video_id, options, step, artifacts, workspace):
            return await translate_vtt_batch(
                parsed_files, target_language, model, summary_processor, workspace, step,
                allow_fallback=allow_fallback,
                checkpoint_dir=export_jobs.root.parent / "translation-checkpoints")
        job_id = export_jobs.start(
            "vtt-batch", {"document_title": f"VTT translation - {len(files)} files - {target_language.upper()}"},
            generate,
        )
        return {"job_id": job_id, "status_url": f"/export_jobs/{job_id}/status"}
    finally:
        for file in files:
            await file.close()


@app.post("/caption_file/{video_id}/{format}")
async def download_caption_file(video_id: str, format: str, request: Request):
    if format not in {"srt", "vtt"}:
        raise HTTPException(status_code=400, detail="Caption format must be srt or vtt")
    video_path = video_processor.get_video_path(video_id)
    if not video_path:
        raise HTTPException(status_code=404, detail="Video not found")
    options = await request.json()
    if not isinstance(options, dict):
        raise HTTPException(status_code=400, detail="Caption options must be an object")
    try:
        captions = validate_captions(options.get("transcript"))
        content = caption_text(captions, await video_duration(video_path), format)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    from urllib.parse import quote
    name = caption_filename(str(options.get("filename") or "video")[:150]) + f".{format}"
    return StreamingResponse(
        iter([content.encode("utf-8")]),
        media_type="text/vtt" if format == "vtt" else "application/x-subrip",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"},
    )


@app.post("/caption_video_jobs/{video_id}")
async def start_caption_video_job(video_id: str, request: Request):
    video_path = video_processor.get_video_path(video_id)
    if not video_path:
        raise HTTPException(status_code=404, detail="Video not found")
    options = await request.json()
    if not isinstance(options, dict):
        raise HTTPException(status_code=400, detail="Caption export options must be an object")
    try:
        captions = validate_captions(options.get("transcript"))
        style = validate_caption_style(options.get("style"))
        language = options.get("caption_language") or detect_transcript_language(captions)
        if not isinstance(language, str) or not re.fullmatch(r"[A-Za-z]{2}", language):
            raise ValueError("Caption language must be a two-letter code.")
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    label = str(options.get("transcript_label") or "Selected transcript")[:200]
    filename = f"{caption_filename(str(options.get('filename') or 'video')[:150])[:97]}_{language.upper()}.mp4"

    async def generate(video_id, options, step, artifacts, workspace):
        step(f"Caption source: {label}")
        return await render_captioned_video(video_path, captions, filename, workspace, step, style)

    job_id = export_jobs.start(video_id, {"document_title": f"Captioned video - {label}"}, generate)
    return {"success": True, "job_id": job_id, "status_url": f"/export_jobs/{job_id}/status"}


@app.post("/caption_preview/{video_id}")
async def caption_preview(video_id: str, request: Request):
    video_path = video_processor.get_video_path(video_id)
    if not video_path:
        raise HTTPException(status_code=404, detail="Video not found")
    options = await request.json()
    if not isinstance(options, dict):
        raise HTTPException(status_code=400, detail="Caption preview options must be an object")
    try:
        captions = validate_captions(options.get("transcript"))
        style = validate_caption_style(options.get("style"))
        at = options.get("at", 0)
        validate_captions([{"start": at, "text": "Preview time"}])
        with export_workspace() as workspace:
            image = await render_caption_preview(video_path, captions, at, style, workspace)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    except RuntimeError as error:
        raise HTTPException(status_code=500, detail=str(error)) from error
    return Response(image, media_type="image/png", headers={"Cache-Control": "no-store"})


@app.post("/caption_track_jobs/{video_id}")
async def start_caption_track_job(video_id: str, request: Request):
    video_path = video_processor.get_video_path(video_id)
    if not video_path:
        raise HTTPException(status_code=404, detail="Video not found")
    options = await request.json()
    if not isinstance(options, dict):
        raise HTTPException(status_code=400, detail="Caption options must be an object")
    ids = options.get("version_ids")
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 16
            or not all(isinstance(value, str) for value in ids) or len(set(ids)) != len(ids)):
        raise HTTPException(status_code=400, detail="Choose between one and sixteen different transcripts")
    tracks = []
    language_codes = {"en": "eng", "de": "deu", "ar": "ara", "pl": "pol",
                      "fr": "fra", "es": "spa", "it": "ita", "pt": "por",
                      "nl": "nld", "ru": "rus", "zh": "zho", "ja": "jpn"}
    try:
        transcript_versions.list_versions(video_id)
        for version_id in ids:
            entry, transcript = transcript_versions.read_version(video_id, version_id)
            captions = validate_captions(transcript)
            language = entry.get("language") or detect_transcript_language(captions)
            tracks.append({"captions": captions, "label": entry["label"],
                           "code": language.upper(),
                           "language": language_codes.get(language.lower(), "und")})
    except (KeyError, FileNotFoundError, ValueError) as error:
        raise HTTPException(status_code=400, detail="A selected transcript is missing or invalid") from error
    codes = "_".join(dict.fromkeys(track["code"] for track in tracks))
    filename = f"{caption_filename(options.get('filename') or 'video')[:75]}_{codes}"

    async def generate(video_id, options, step, artifacts, workspace):
        return await render_selectable_captions(video_path, tracks, filename, workspace, step)

    job_id = export_jobs.start(
        video_id, {"document_title": "Captioned video - Selectable tracks"}, generate,
        caption_tracks=[{"label": track["label"], "language": track["language"],
                         "code": track["code"].lower()} for track in tracks],
    )
    return {"success": True, "job_id": job_id, "status_url": f"/export_jobs/{job_id}/status"}


def caption_copy_path(video_id, job_id):
    if not isinstance(job_id, str):
        raise HTTPException(status_code=400, detail="Invalid video copy ID")
    job = read_export_job(job_id)
    if (job["video_id"] != video_id or job["status"] != "complete"
            or not job["title"].startswith("Captioned video - ")
            or not job.get("filename", "").lower().endswith(".mp4")):
        raise HTTPException(status_code=400, detail="Choose a completed caption copy of this video")
    try:
        return export_jobs.file(job_id, job["download_file"])
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Video copy is missing") from error


@app.get("/caption_copy/{video_id}/{job_id}")
async def stream_caption_copy(video_id: str, job_id: str, range: Optional[str] = Header(None)):
    return await video_processor.stream_video(str(caption_copy_path(video_id, job_id)), range)


@app.get("/caption_copy/{video_id}/{job_id}/tracks/{index}")
async def caption_copy_track(video_id: str, job_id: str, index: int):
    caption_copy_path(video_id, job_id)
    job = read_export_job(job_id)
    if index < 0 or index >= len(job.get("caption_tracks", [])):
        raise HTTPException(status_code=404, detail="Caption track not found")
    try:
        path = export_jobs.file(job_id, f"track-{index}.vtt")
    except FileNotFoundError as error:
        raise HTTPException(status_code=404, detail="Caption track is missing") from error
    return FileResponse(path, media_type="text/vtt")


@app.post("/export_chapters/{video_id}")
async def export_chapters_endpoint(video_id: str, request: Request):
    return await export_chapters(video_id, request)


@app.post("/export_jobs/{video_id}")
async def start_export_job(video_id: str, request: Request):
    if not video_processor.get_video_path(video_id):
        raise HTTPException(status_code=404, detail="Video not found")
    options = await request.json()
    if not isinstance(options, dict):
        raise HTTPException(status_code=400, detail="Export options must be an object")

    async def generate(video_id, options, step, artifacts, export_root):
        class ExportRequest:
            async def json(self):
                return options
        return await export_chapters(video_id, ExportRequest(), step, artifacts, export_root)

    job_id = export_jobs.start(video_id, options, generate)
    return {"success": True, "job_id": job_id, "status_url": f"/export_jobs/{job_id}/status"}


def read_export_job(job_id):
    try:
        return export_jobs.read(job_id)
    except (ValueError, FileNotFoundError):
        raise HTTPException(status_code=404, detail="Export not found")


@app.get("/export_jobs/{job_id}/status")
async def export_job_status(job_id: str):
    return read_export_job(job_id)


@app.post("/export_jobs/{job_id}/cancel")
async def cancel_caption_export(job_id: str):
    state = read_export_job(job_id)
    if not state["title"].startswith("Captioned video - "):
        raise HTTPException(status_code=400, detail="Only captioned-video exports can be stopped here")
    try:
        return export_jobs.cancel(job_id)
    except ValueError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error


@app.get("/saved_exports/{video_id}")
async def saved_exports(video_id: str):
    return {"exports": export_jobs.list(video_id)}

@app.get("/saved_caption_videos")
async def saved_caption_videos(request: Request):
    return {"exports": [
        job for job in export_jobs.list()
        if job["title"].startswith("Captioned video - ")
        and instructor_lms.legacy_video_access_allowed(request, job["video_id"])
    ]}


@app.get("/export_jobs/{job_id}/download")
async def download_export_job(job_id: str):
    state = read_export_job(job_id)
    if state["status"] != "complete":
        raise HTTPException(status_code=409, detail="Export is not complete")
    try:
        path = export_jobs.file(job_id, state["download_file"])
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Export download not found")
    return FileResponse(path, filename=state["filename"])


@app.get("/export_jobs/{job_id}/webpage/{filename}")
async def open_export_webpage(job_id: str, filename: str):
    state = read_export_job(job_id)
    if state["status"] != "complete":
        raise HTTPException(status_code=409, detail="Export is not complete")
    try:
        path = export_jobs.file(job_id, filename, webpage=True)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Export asset not found")
    return FileResponse(path)


async def export_chapters(video_id: str, request: Request, on_step=None, on_artifacts=None, export_root=None):
    """Create a ZIP containing chapter clips, screenshots, and transcripts."""
    options = await request.json()
    export_root = Path(export_root) if export_root is not None else EXPORTS_DIR
    step = on_step or (lambda message: None)
    step("Reading export options and saved chapters, slides and transcript")
    interval_minutes = options.get("interval_minutes")
    transcript_language = str(options.get("transcript_language", "")).strip()
    if transcript_language and transcript_language not in {"de", "en", "ar", "pl"}:
        raise HTTPException(status_code=400, detail="Invalid transcript language")
    chapter_grouping = options.get("chapter_grouping", "topic")
    if chapter_grouping not in {"topic", "slides", "combined"}:
        raise HTTPException(status_code=400, detail="Invalid chapter grouping")
    timestamp_mode = options.get("timestamp_mode", "subpart")
    if timestamp_mode not in {"original", "part", "subpart"}:
        raise HTTPException(status_code=400, detail="Invalid timestamp mode")
    subpart_mode = options.get("subpart_mode", "both")
    if subpart_mode not in {"points", "slides", "both"}:
        raise HTTPException(status_code=400, detail="Invalid subpart mode")
    format_selected = any(name.startswith("include_") for name in options)
    export_flags = {name: bool(options.get(name, not format_selected and name == "include_webpage")) for name in (
        "include_images", "include_transcripts", "include_clips",
        "include_word", "include_pdf", "include_webpage", "include_outline", "include_scorm",
        "include_section_clips",
        "include_screenshot_transcript",
    )}
    video_scope = options.get("video_scope", "both" if export_flags["include_section_clips"] else "chapters")
    if video_scope not in {"chapters", "parts", "both"}:
        raise HTTPException(400, "Invalid video scope; choose chapters, parts or both.")
    video_requested = any(export_flags[name] for name in ("include_clips", "include_webpage", "include_scorm"))
    chapter_videos = video_requested and video_scope != "parts"
    export_flags["include_section_clips"] = export_flags["include_section_clips"] or (
        video_requested and video_scope in {"parts", "both"})
    if not any(export_flags.values()):
        raise HTTPException(status_code=400, detail="Select at least one export option")
    video_path = (str(caption_copy_path(video_id, options["media_export_id"]))
                  if options.get("media_export_id") else video_processor.get_video_path(video_id))
    clip_stream_options = (["-map", "0:v:0", "-map", "0:a?", "-map", "0:s?", "-c:s", "mov_text"]
                           if options.get("media_export_id") else [])
    chapter_language = options.get("chapter_language", transcript_language)
    slide_title_language = options.get("slide_title_language", chapter_language)
    if chapter_language not in ("", "en", "de", "ar", "pl") or slide_title_language not in ("", "en", "de", "ar", "pl"):
        raise HTTPException(400, "Invalid chapter or slide title language")
    translated_summary_path = (
        SUMMARIES_DIR / f"{video_id}_summary_{chapter_language}.json"
        if chapter_language else None
    )
    summary_path = translated_summary_path if translated_summary_path and translated_summary_path.is_file() else SUMMARIES_DIR / f"{video_id}.json"
    if not video_path:
        raise HTTPException(status_code=404, detail="Video not found")
    scene_path = SCENES_DIR / f"{video_id}.json"
    screenshot_html = None
    if export_flags["include_screenshot_transcript"]:
        from slide_exports import SlideExportError, build_slide_transcript_html
        screenshot_transcript = options.get("screenshot_transcript")
        if screenshot_transcript is None:
            candidates = (
                [TRANSCRIPTS_DIR / f"{video_id}_translated_{transcript_language}.json"]
                if transcript_language else []
            ) + [
                TRANSCRIPTS_DIR / f"{video_id}_whisper.json",
                TRANSCRIPTS_DIR / f"{video_id}_youtube.json",
                TRANSCRIPTS_DIR / f"{video_id}.json",
            ]
            screenshot_transcript = []
            for candidate in candidates:
                if candidate.is_file():
                    screenshot_transcript = json.loads(candidate.read_text(encoding="utf-8"))
                    break
        screenshot_title = str(options.get("document_title", "")).strip() or Path(video_path).stem
        step("Building screenshots and corresponding transcript HTML; no summaries or video encoding")
        try:
            screenshot_html = await asyncio.to_thread(
                build_slide_transcript_html, video_id, screenshot_transcript,
                SCENES_DIR, FULLSIZE_IMAGES_DIR, screenshot_title, slide_title_language=slide_title_language,
            )
        except SlideExportError as error:
            raise HTTPException(status_code=error.status_code, detail=error.detail) from error
        if not any(value for name, value in export_flags.items() if name != "include_screenshot_transcript"):
            export_root.mkdir(parents=True, exist_ok=True)
            requested_name = str(options.get("export_filename", "")).strip() or f"{screenshot_title}_screenshots_transcript"
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", requested_name).strip("._-") or "screenshots_transcript"
            output = export_root / (Path(safe_name).stem + ".html" if Path(safe_name).suffix else safe_name + ".html")
            output.write_text(screenshot_html, encoding="utf-8")
            if on_artifacts:
                with export_workspace(step) as directory:
                    index = Path(directory) / "index.html"
                    index.write_text(screenshot_html, encoding="utf-8")
                    on_artifacts(Path(directory), [index], screenshot_title)
            return FileResponse(output, media_type="text/html", filename=output.name)
    if interval_minutes is None and chapter_grouping in {"slides", "combined"} and not scene_path.is_file():
        if chapter_grouping == "slides":
            raise HTTPException(status_code=400, detail="Detect slides before exporting by slide changes")

    try:
        scene_chapters = []
        if scene_path.is_file():
            with scene_path.open("r", encoding="utf-8") as file:
                scene_chapters = chapter_boundaries_from_scenes(localized_scenes(json.load(file), slide_title_language))
        if interval_minutes is not None:
            try:
                interval_seconds = float(interval_minutes) * 60
            except (TypeError, ValueError):
                raise HTTPException(status_code=400, detail="Interval duration must be a number of minutes")
            if interval_seconds <= 0:
                raise HTTPException(status_code=400, detail="Interval duration must be greater than zero")
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(video_path)],
                check=True, capture_output=True, text=True
            )
            duration = float(probe.stdout.strip())
            chapters = [
                {"timestamp": format_chapter_timestamp(start), "title": f"Interval {index + 1}"}
                for index, start in enumerate(
                    range(0, max(1, int(duration)), max(1, int(interval_seconds)))
                )
            ]
        else:
            topic_chapters = []
            if summary_path.is_file():
                with summary_path.open("r", encoding="utf-8") as file:
                    topic_chapters = chapter_boundaries_from_topics(json.load(file))
                if translated_summary_path and summary_path != translated_summary_path:
                    # The saved chapters are in another language: keep their
                    # timestamps, but let the export rewrite summaries and sections.
                    step("Chapters are not available in the transcript language; writing sections from the transcript")
                    for chapter in topic_chapters:
                        chapter.pop("summary", None)
                        chapter.pop("sections", None)
            if scene_path.is_file():
                with scene_path.open("r", encoding="utf-8") as file:
                    scene_chapters = chapter_boundaries_from_scenes(localized_scenes(json.load(file), slide_title_language))
            if chapter_grouping == "topic":
                chapters = topic_chapters
            elif chapter_grouping == "slides":
                chapters = scene_chapters
            else:
                # Keep topics as the top-level parts so slide changes can be
                # represented as subparts in the outline.
                chapters = topic_chapters
        if not isinstance(chapters, list) or not chapters:
            if chapter_grouping == "slides":
                raise HTTPException(status_code=400, detail="Detect slides before exporting by slide changes")
            # Keep asset and transcript exports usable when AI chapter
            # generation failed. The full video becomes one export part.
            chapters = [{"timestamp": "00:00", "title": "Full video"}]

        transcript = []
        transcript_candidates = (
            [TRANSCRIPTS_DIR / f"{video_id}_translated_{transcript_language}.json"]
            if transcript_language else []
        ) + (
            [TRANSCRIPTS_DIR / f"{video_id}_{options['transcript_source']}.json"]
            if not transcript_language and options.get("transcript_source") in ("uploaded", "youtube", "whisper") else []
        ) + [
            TRANSCRIPTS_DIR / f"{video_id}_whisper.json",
            TRANSCRIPTS_DIR / f"{video_id}_youtube.json",
            TRANSCRIPTS_DIR / f"{video_id}.json",
        ]
        for transcript_path in transcript_candidates:
            if transcript_path.is_file():
                with transcript_path.open("r", encoding="utf-8") as file:
                    transcript = json.load(file)
                break
        transcript = export_sentences(transcript)
        step(f"Reconstructed {len(transcript)} complete transcript sentences")
        transcript_required = any((
            export_flags["include_transcripts"],
            export_flags["include_word"],
            export_flags["include_pdf"],
            export_flags["include_webpage"],
            export_flags["include_outline"],
            export_flags["include_scorm"],
        ))
        if not transcript and transcript_required:
            raise HTTPException(status_code=400, detail="No transcript available")
        speaker_names = {}
        speaker_meta_path = TRANSCRIPTS_DIR / f"{video_id}_whisper_meta.json"
        if speaker_meta_path.is_file():
            try:
                speaker_names = json.loads(
                    speaker_meta_path.read_text(encoding="utf-8")
                ).get("speaker_names", {})
            except (OSError, json.JSONDecodeError):
                speaker_names = {}

        chapter_data = align_export_chapters(chapters, transcript)
        if not chapter_data:
            raise HTTPException(status_code=400, detail="Chapter timestamps are invalid")

        export_dir = export_root / video_id
        export_dir.mkdir(parents=True, exist_ok=True)
        zip_path = export_root / f"{video_id}_chapters.zip"
        direct_export_path = None
        document_title = Path(video_path).stem
        source_filename = document_title
        metadata_path = VIDEO_DIR / "metadata.json"
        if metadata_path.is_file():
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
                document_title = Path(
                    metadata.get(video_id, {}).get("filename", document_title)
                ).stem or document_title
            except (OSError, json.JSONDecodeError):
                pass
        requested_title = str(options.get("document_title", "")).strip()
        if requested_title:
            document_title = requested_title
        with export_workspace(step) as temp_dir_name:
            temp_dir = Path(temp_dir_name)
            if screenshot_html is not None:
                (temp_dir / "screenshots_transcript.html").write_text(screenshot_html, encoding="utf-8")
            generic_name = (
                bool(re.fullmatch(r"[0-9a-f]{32,64}", document_title, re.IGNORECASE))
                or document_title.lower() in {"video", "meeting", "recording", "input"}
            )
            topic_title = next(
                (
                    str(chapter.get("title", "")).strip()
                    for chapter in chapter_data
                    if str(chapter.get("title", "")).strip()
                    and not str(chapter.get("title", "")).lower().startswith(("part ", "chapter "))
                ),
                "",
            )
            document_subtitle = f"Source clip: {source_filename}" if topic_title and generic_name else None
            if topic_title and generic_name:
                document_title = topic_title
            export_title = re.sub(r"[^A-Za-z0-9._-]+", "_", document_title).strip("._-")
            export_title = export_title or f"video_{video_id}"
            requested_filename = re.sub(
                r"[^A-Za-z0-9._-]+", "_", str(options.get("export_filename", "")).strip()
            ).strip("._-")
            zip_path = export_root / (
                requested_filename if requested_filename.lower().endswith(".zip")
                else requested_filename + ".zip"
            ) if requested_filename else export_root / f"{export_title}_chapters.zip"
            chaptered_lines = [f"# {document_title}", ""]
            chapter_files = []
            image_cache = {}
            section_image_cache = {}
            overlap_seconds = 1.0 if options.get("clip_overlap", True) else 0.0
            include_slide_text = bool(options.get("include_slide_text", False))
            if include_slide_text and not any(scene.get("slide_text") for scene in scene_chapters):
                step("Slide content: no slide text found yet. Run text extraction (OCR) on the slides first")
            for chapter in chapter_data:
                number = chapter["index"]
                chapter["clip_start"] = max(0.0, chapter["start"] - (overlap_seconds if number > 1 else 0.0))
                step(f"Part {number}/{len(chapter_data)}: preparing {chapter['title']}")
                safe_title = re.sub(r"[^A-Za-z0-9_-]+", "_", chapter["title"]).strip("_")[:80] or f"chapter_{number}"
                base_name = f"{number:02d}_{safe_title}"
                clip_path = temp_dir / f"{number:02d}-{safe_title}.mp4"
                image_path = temp_dir / f"{base_name}.jpg"
                transcript_path = temp_dir / f"{base_name}.txt"

                ffmpeg_clip = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-ss", str(chapter["clip_start"]),
                    "-i", str(video_path),
                ]
                if chapter["end"] is not None:
                    ffmpeg_clip.extend(["-t", str(chapter["end"] - chapter["clip_start"])])
                ffmpeg_clip.extend([
                    *clip_stream_options, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-c:a", "aac", str(clip_path),
                ])
                if chapter_videos:
                    ffmpeg_clip[0] = media_executable("ffmpeg")
                    step(f"Part {number}/{len(chapter_data)}: encoding video clip with FFmpeg")
                    if chapter["clip_start"] < chapter["start"]:
                        step(f"Clip starts {chapter['start'] - chapter['clip_start']:.1f}s early to preserve speech at the boundary")
                    from ffmpeg_tools import encode_export_clip
                    await encode_export_clip(
                        ffmpeg_clip, step, f"Part {number}/{len(chapter_data)}",
                        chapter["end"] - chapter["clip_start"] if chapter["end"] is not None else None,
                    )
                if export_flags["include_images"] or export_flags["include_word"] or export_flags["include_pdf"] or export_flags["include_webpage"] or export_flags["include_scorm"]:
                    prepare_export_image(
                        video_id, video_path, chapter["start"], scene_chapters,
                        image_path, image_cache, step,
                    )

                chapter_transcript = [
                    item for item in transcript
                    if chapter["start"] <= float(item.get("start", 0))
                    and (chapter["end"] is None or float(item.get("start", 0)) < chapter["end"])
                ]
                def format_export_transcript_item(item):
                    speaker = item.get("speaker")
                    speaker_prefix = (
                        f"[{speaker_names.get(speaker, speaker)}] " if speaker else ""
                    )
                    return (
                        f"[{format_chapter_timestamp(float(item.get('start', 0)))}] "
                        f"{speaker_prefix}{item.get('text', '').strip()}"
                    )

                transcript_text = "\n".join(
                    format_export_transcript_item(item) for item in chapter_transcript
                )
                if timestamp_mode != "original":
                    transcript_lines = transcript_text.splitlines()
                    if timestamp_mode == "part":
                        transcript_lines = [
                            re.sub(r"^\[[^\]]+\]\s*", "", line)
                            for line in transcript_lines
                        ]
                    else:
                        transcript_lines = [
                            line if index == 0 else re.sub(r"^\[[^\]]+\]\s*", "", line)
                            for index, line in enumerate(transcript_lines)
                        ]
                    transcript_text = "\n".join(transcript_lines)
                if export_flags["include_transcripts"] or export_flags["include_word"] or export_flags["include_pdf"] or export_flags["include_webpage"] or export_flags["include_scorm"] or export_flags["include_outline"]:
                    transcript_path.write_text(transcript_text + "\n", encoding="utf-8")
                chapter_files.append({
                    "image": image_path,
                    "clip": clip_path,
                    "transcript": transcript_path,
                    "outline_points": [],
                    "slide_subparts": [
                        scene for scene in scene_chapters
                        if chapter["start"] <= export_slide_start(scene)
                        and (chapter["end"] is None or export_slide_start(scene) < chapter["end"])
                    ],
                })
                files = chapter_files[-1]
                files["slide_content"] = (
                    chapter_slide_content(chapter, scene_chapters) if include_slide_text else []
                )
                needs_structure = any(export_flags[name] for name in (
                    "include_word", "include_pdf", "include_webpage", "include_outline", "include_scorm",
                    "include_section_clips",
                ))
                if needs_structure:
                    chapter_slides = [
                        export_slide_start(scene) for scene in files["slide_subparts"]
                    ] if subpart_mode in {"slides", "both"} else []
                    ai_extras = {}
                    saved_points = saved_section_points(chapter)
                    if saved_points or chapter.get("user_edited"):
                        # Sections were already written when chapters were generated; reuse them.
                        step(f"Part {number}/{len(chapter_data)}: using the saved chapter sections")
                        points, point_method = saved_points, "Saved chapter sections"
                        chapter["summary"] = chapter.get("summary")
                    else:
                        step(f"Part {number}/{len(chapter_data)}: generating title, summary and key points")
                        points, point_method, chapter["summary"] = await export_key_points(
                            chapter_transcript, [chapter["start"], *chapter_slides], ai_extras,
                        )
                    if ai_extras.get("title") and not chapter.get("title_edited"):
                        chapter["original_title"] = chapter["title"]
                        chapter["title"] = ai_extras["title"]
                    if subpart_mode in {"points", "both"}:
                        files["outline_points"], files["point_method"] = points, point_method
                    else:
                        files["point_method"] = "Slide-based sections"
                    files["subparts"] = build_export_subparts(
                        chapter, chapter_transcript, files["outline_points"], scene_chapters, subpart_mode,
                        ai_extras.get("section_titles"),
                    )
                    for subpart_index, subpart in enumerate(files["subparts"], start=1):
                        subpart["transcript"] = "\n".join(
                            format_export_transcript_item(item) if timestamp_mode == "original"
                            else re.sub(r"^\[[^\]]+\]\s*", "", format_export_transcript_item(item))
                            for item in subpart["sentences"]
                        )
                        if not subpart["slides"] and (export_flags["include_webpage"] or export_flags["include_scorm"]):
                            subpart["image"] = temp_dir / f"section_{number:02d}_{subpart_index:02d}.jpg"
                            prepare_export_image(
                                video_id, video_path, subpart["start"], [],
                                subpart["image"], section_image_cache, step,
                            )
                        for scene in subpart["slides"]:
                            slide_start = export_slide_start(scene)
                            scene["image"] = temp_dir / f"slide_{int(slide_start * 1000):010d}.jpg"
                            if not scene["image"].is_file() and any(export_flags[name] for name in (
                                "include_webpage", "include_scorm", "include_word", "include_pdf", "include_outline",
                            )):
                                prepare_export_image(
                                    video_id, video_path, slide_start, scene_chapters,
                                    scene["image"], image_cache, step,
                                )
                    if export_flags["include_section_clips"]:
                        for subpart_index, subpart in enumerate(files["subparts"], start=1):
                            if len(files["subparts"]) == 1 and chapter_videos:
                                subpart["clip"] = clip_path
                                subpart["clip_start"] = chapter["clip_start"]
                                continue
                            section_end = (
                                files["subparts"][subpart_index]["start"]
                                if subpart_index < len(files["subparts"]) else chapter["end"]
                            )
                            section_start = max(chapter["clip_start"], subpart["start"] - overlap_seconds)
                            section_title = re.sub(r"[^A-Za-z0-9_-]+", "_", subpart["title"]).strip("_")[:60] or "Section"
                            section_clip = temp_dir / f"{number:02d}_{subpart_index:02d}-{section_title}.mp4"
                            if len(files["subparts"]) == 1:
                                section_clip = clip_path
                            command = [
                                media_executable("ffmpeg"), "-y", "-hide_banner", "-loglevel", "error",
                                "-ss", str(section_start), "-i", str(video_path),
                            ]
                            if section_end is not None:
                                command.extend(["-t", str(max(0.1, section_end - section_start))])
                            command.extend([
                                *clip_stream_options, "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                                "-c:a", "aac", str(section_clip),
                            ])
                            step(f"Part {number}/{len(chapter_data)}: encoding section {number}.{subpart_index} clip")
                            from ffmpeg_tools import encode_export_clip
                            await encode_export_clip(
                                command, step, f"Section {number}.{subpart_index}",
                                section_end - section_start if section_end is not None else None,
                            )
                            subpart["clip"] = section_clip
                            subpart["clip_start"] = section_start
                            if len(files["subparts"]) == 1:
                                files["clip"] = section_clip
                chaptered_lines.extend([
                    f"## Part {number}: {chapter['title']}",
                    f"Start: {format_chapter_timestamp(chapter['start'])}",
                    "",
                    transcript_text,
                    "",
                ])

            if export_flags["include_transcripts"]:
                (temp_dir / "transcript_by_chapter.md").write_text("\n".join(chaptered_lines), encoding="utf-8")
            if export_flags["include_transcripts"]:
                (temp_dir / "chapters.json").write_text(json.dumps(chapter_data, indent=2), encoding="utf-8")
            export_rtl = is_rtl_text(
                " ".join(item.get("text", "") for item in transcript[:200]), transcript_language,
            )
            if export_flags["include_word"] or export_flags["include_pdf"]:
                step("Building Word/PDF documents")
                if export_rtl and export_flags["include_pdf"] and pdf_rtl_support() is None:
                    step("PDF: right-to-left text support is missing (install arabic-reshaper and python-bidi)")
            create_combined_chapter_documents(
                chapter_data, chapter_files,
                temp_dir / "chapter_document.pdf" if export_flags["include_pdf"] else None,
                temp_dir / "chapter_document.docx" if export_flags["include_word"] else None,
                pdf_text=export_flags["include_pdf"], pdf_images=export_flags["include_pdf"],
                word_text=export_flags["include_word"], word_images=export_flags["include_word"],
                document_title=document_title,
                document_subtitle=document_subtitle,
                timestamp_mode=timestamp_mode,
                rtl=export_rtl,
            )
            if export_flags["include_webpage"] or export_flags["include_scorm"]:
                step("Building HTML webpage")
                show_section_times = timestamp_mode != "part"

                def seek_link(clip_index, clip_start, seconds, label, css_class="seek"):
                    files = chapter_files[clip_index - 1]
                    video_id = f"video-{clip_index}"
                    path = files["clip"]
                    if not chapter_videos and files.get("subparts"):
                        selected = [(i, part) for i, part in enumerate(files["subparts"], 1)
                                    if part["start"] <= seconds]
                        part_index, part = selected[-1] if selected else (1, files["subparts"][0])
                        path, clip_start = part["clip"], part["clip_start"]
                        if len(files["subparts"]) > 1:
                            video_id += f"-{part_index}"
                    offset = max(0.0, seconds - clip_start)
                    clip = html.escape(path.name, quote=True)
                    return (
                        f"<a class=\"{css_class}\" href=\"{clip}#t={offset:.3f}\" "
                        f"data-video=\"{video_id}\" data-t=\"{offset:.3f}\">{label}</a>"
                    )

                html_language = html.escape(transcript_language or ("ar" if export_rtl else "en"))
                html_direction = ' dir="rtl"' if export_rtl else ""
                webpage_parts = [
                    f"<!doctype html><html lang=\"{html_language}\"{html_direction}><head><meta charset=\"utf-8\">",
                    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">",
                    f"<title>{html.escape(document_title)}</title>",
                    "<style>:root{--brand:#4f46e5;--text:#1f2330;--muted:#5d6475;--line:#e3e6ee;--soft:#f5f6fb}"
                    "*{box-sizing:border-box}body{font-family:system-ui,-apple-system,'Segoe UI',Roboto,Arial,sans-serif;"
                    "max-width:1000px;margin:0 auto;padding:2rem 1rem 4rem;color:var(--text);line-height:1.55}"
                    "h1{font-size:1.9rem;margin:0 0 .25rem}h2{font-size:1.35rem;margin:0}h3{font-size:1rem;margin:0;display:inline}"
                    ".subtitle{color:var(--muted);margin:0 0 1.5rem}"
                    ".outline{background:var(--soft);border:1px solid var(--line);border-radius:12px;padding:1rem 1.25rem;margin:1.5rem 0 2rem}"
                    ".outline h2{font-size:1.05rem;margin-bottom:.5rem}.outline ol{margin:0;padding-inline-start:1.4rem}"
                    ".outline li{margin:.2rem 0}.outline ol ol{list-style:none;padding-inline-start:1rem;font-size:.92rem}"
                    ".outline a{color:var(--text);text-decoration:none}.outline a:hover{color:var(--brand);text-decoration:underline}"
                    ".outline-head{display:flex;align-items:center;justify-content:space-between;gap:1rem;margin-bottom:.5rem}"
                    ".outline-head h2{margin:0}.outline-toggle{font:inherit;font-size:.82rem;color:var(--brand);background:none;"
                    "border:1px solid var(--line);border-radius:6px;padding:.15rem .6rem;cursor:pointer}"
                    ".outline-chapter>summary{cursor:pointer}.outline-chapter>summary::marker{color:var(--brand)}"
                    ".outline-chapter>ol{margin:.2rem 0 .4rem}"
                    ".slide-content{margin:1rem 0;padding:.5rem 1rem;background:var(--soft);border-radius:10px}"
                    ".slide-content>summary{font-weight:600;cursor:pointer;color:var(--brand)}"
                    ".slide-content h4{font-size:.95rem;margin:.75rem 0 .2rem}.slide-content ul{margin:.2rem 0 .5rem}"
                    ".time{color:var(--muted);font-variant-numeric:tabular-nums;font-size:.85em;white-space:nowrap}"
                    "section.chapter{border-top:1px solid var(--line);padding:2rem 0;scroll-margin-top:1rem}"
                    "img,video{max-width:100%;display:block}video{width:100%;border-radius:10px;background:#000;margin:1rem 0}"
                    ".chapter-summary{font-size:1.05rem;margin:.75rem 0}"
                    "figure{margin:0}.chapter-heading,.subpart-heading{display:flex;align-items:center;gap:1rem;flex-wrap:wrap}"
                    ".export-thumbnail{margin:.5rem 0;width:160px;max-width:100%;flex-shrink:0}"
                    ".export-thumbnail img{width:160px;height:90px;object-fit:contain;margin:0;cursor:zoom-in;border-radius:6px;border:1px solid var(--line)}"
                    ".export-thumbnail figcaption{font-size:.78rem;color:var(--muted);overflow-wrap:anywhere;margin:.25rem 0}"
                    ".chapter-subparts{margin-block:1rem 0;margin-inline:1.5rem 0;padding-inline-start:1rem;border-inline-start:3px solid var(--line)}"
                    ".chapter-subparts>summary{font-weight:600;cursor:pointer;color:var(--brand)}"
                    ".subpart{margin-block:.35rem;margin-inline:1rem 0;padding:.35rem 0}.subpart>summary{cursor:pointer}"
                    ".subpart ul{margin:.5rem 0}.seek{color:var(--brand);text-decoration:none;font-size:.9rem;margin-inline-end:.75rem}"
                    ".seek:hover{text-decoration:underline}.transcript>summary{cursor:pointer;color:var(--muted);font-size:.9rem}"
                    "pre{white-space:pre-wrap;font-family:inherit;background:var(--soft);padding:.75rem 1rem;border-radius:8px;margin:.5rem 0}"
                    "@media print{details{display:block}video{display:none}}</style></head><body>",
                    f"<h1>{html.escape(document_title)}</h1>",
                    '<p id="media-help" role="alert" hidden>'
                    'Pictures or videos could not be loaded. If you downloaded a ZIP, use Extract All '
                    'and then open index.html from the extracted folder. Keep the HTML, JPG and MP4 files '
                    'together. You can also use Saved exports &gt; Open in the app.</p>',
                    "<script>function showMediaHelp(){document.getElementById('media-help').hidden=false;}"
                    "document.addEventListener('error',function(event){"
                    "if(event.target.matches&&event.target.matches('img,video'))showMediaHelp();},true);"
                    "document.addEventListener('DOMContentLoaded',function(){"
                    "document.querySelectorAll('img').forEach(function(image){"
                    "if(image.complete&&!image.naturalWidth)showMediaHelp();});"
                    "document.querySelectorAll('video').forEach(function(video){"
                    "if(video.error)showMediaHelp();});});</script>",
                ]
                if export_flags["include_scorm"]:
                    webpage_parts.insert(1, "<script src=\"scorm_api.js\"></script>")
                if document_subtitle:
                    webpage_parts.append(f"<p class=\"subtitle\">{html.escape(document_subtitle)}</p>")
                has_outline_sections = any(len(files.get("subparts", [])) > 1 for files in chapter_files)
                outline = ["<nav class=\"outline\" aria-label=\"Course outline\"><div class=\"outline-head\"><h2>Course outline</h2>"]
                if has_outline_sections:
                    outline.append(
                        "<button type=\"button\" class=\"outline-toggle\" onclick=\"var d=document.querySelectorAll("
                        "'.outline-chapter'),o=[].some.call(d,function(x){return !x.open});"
                        "d.forEach(function(x){x.open=o});this.textContent=o?'Collapse all':'Expand all'\">Expand all</button>"
                    )
                outline.append("</div><ol>")
                for chapter, files in zip(chapter_data, chapter_files):
                    chapter_link = (
                        f"<a href=\"#part-{chapter['index']}\">{html.escape(chapter['title'])}</a> "
                        f"<span class=\"time\">{format_chapter_timestamp(chapter['start'])}</span>"
                    )
                    if len(files.get("subparts", [])) > 1:
                        outline.append(
                            f"<li><details class=\"outline-chapter\"><summary>{chapter_link}</summary><ol>" + "".join(
                                f"<li><a href=\"#part-{chapter['index']}-{subpart_index}\">"
                                f"{chapter['index']}.{subpart_index} {html.escape(subpart['title'])}</a></li>"
                                for subpart_index, subpart in enumerate(files["subparts"], start=1)
                            ) + "</ol></details></li>"
                        )
                    else:
                        outline.append(f"<li>{chapter_link}</li>")
                outline.append("</ol></nav>")
                webpage_parts.extend(outline)
                for chapter, files in zip(chapter_data, chapter_files):
                    image_name = files["image"].name
                    clip_name = files["clip"].name
                    summary = chapter.get("summary")
                    webpage_parts.extend([
                        f"<section class=\"chapter\" id=\"part-{chapter['index']}\"><div class=\"chapter-heading\">",
                        export_thumbnail(image_name, chapter["title"], f"{chapter['index']}: "),
                        f"<div><h2 title=\"{html.escape(chapter['title'], quote=True)}\">Part {chapter['index']}: "
                        f"{html.escape(chapter['title'])}</h2>"
                        f"<span class=\"time\">{format_chapter_timestamp(chapter['start'])}</span></div></div>",
                    ])
                    if summary:
                        webpage_parts.append(f"<p class=\"chapter-summary\">{html.escape(summary)}</p>")
                    if files.get("slide_content"):
                        webpage_parts.append("<details class=\"slide-content\" open><summary>Slide content</summary>")
                        for slide in files["slide_content"]:
                            webpage_parts.append(
                                f"<h4>Slide {slide['number']} "
                                + seek_link(
                                    chapter["index"], chapter["clip_start"], max(slide["start"], chapter["start"]),
                                    f"({format_chapter_timestamp(slide['start'])})", "time",
                                )
                                + "</h4><ul>"
                                + "".join(f"<li>{html.escape(line)}</li>" for line in slide["lines"])
                                + "</ul>"
                            )
                        webpage_parts.append("</details>")
                    multiple_parts = len(files["subparts"]) > 1
                    if chapter_videos or not multiple_parts:
                        webpage_parts.append(
                            f"<video id=\"video-{chapter['index']}\" controls preload=\"metadata\" src=\"{html.escape(clip_name)}\"></video>")
                    if multiple_parts:
                        webpage_parts.append("<details class=\"chapter-subparts\" open><summary>Sections</summary>")
                    for subpart_index, subpart in enumerate(files["subparts"], start=1):
                        subpart_timestamp = (
                            f" ({format_chapter_timestamp(subpart['start'])})"
                            if show_section_times else ""
                        )
                        if multiple_parts:
                            webpage_parts.append(
                            f"<details class=\"subpart\" id=\"part-{chapter['index']}-{subpart_index}\">"
                            f"<summary><h3 title=\"{html.escape(subpart['title'], quote=True)}\">"
                            f"{chapter['index']}.{subpart_index} {html.escape(subpart['title'])}"
                            f"{subpart_timestamp}</h3></summary>"
                        )
                        if subpart["points"]:
                            webpage_parts.append("<ul>" + "".join(
                                f"<li>{html.escape(point['text'])}</li>" for point in subpart["points"]
                            ) + "</ul>")
                        webpage_parts.append("<div class=\"subpart-heading\">")
                        for scene in subpart["slides"]:
                            webpage_parts.append(export_thumbnail(
                                scene["image"].name, scene["title"] if scene.get("title_edited") else subpart["title"],
                                f"{scene['image_index'] + 1}: ",
                            ))
                        if not subpart["slides"]:
                            webpage_parts.append(export_thumbnail(subpart["image"].name, subpart["title"]))
                        webpage_parts.append("</div><p>")
                        webpage_parts.append(seek_link(
                            chapter["index"], chapter["clip_start"], subpart["start"],
                            f"&#9654; Play from {format_chapter_timestamp(subpart['start'])}",
                        ))
                        for scene in subpart["slides"]:
                            slide_start = export_slide_start(scene)
                            webpage_parts.append(seek_link(
                                chapter["index"], chapter["clip_start"], slide_start,
                                f"Slide {scene['image_index'] + 1}: {format_chapter_timestamp(slide_start)}",
                            ))
                        webpage_parts.append("</p>")
                        if subpart.get("clip") and multiple_parts:
                            webpage_parts.append(
                                f"<video id=\"video-{chapter['index']}-{subpart_index}\" class=\"section-video\" controls preload=\"none\" "
                                f"src=\"{html.escape(subpart['clip'].name, quote=True)}\"></video>"
                            )
                        webpage_parts.append(
                            "<details class=\"transcript\"><summary>Transcript</summary>"
                            f"<pre>{html.escape(subpart['transcript'])}</pre></details>"
                            + ("</details>" if multiple_parts else "")
                        )
                    webpage_parts.append(("</details>" if multiple_parts else "") + "</section>")
                webpage_parts.append(
                    "<script>document.addEventListener('click',function(event){"
                    "var link=event.target.closest('a[data-video]');if(!link)return;"
                    "var video=document.getElementById(link.dataset.video);if(!video)return;"
                    "event.preventDefault();video.currentTime=parseFloat(link.dataset.t)||0;"
                    "video.scrollIntoView({behavior:'smooth',block:'center'});video.play();});</script>"
                )
                webpage_parts.append("</body></html>")
                (temp_dir / "index.html").write_text("\n".join(webpage_parts), encoding="utf-8")
            if export_flags["include_outline"]:
                outline_document = Document()
                outline_document.add_heading(document_title, level=0)
                if document_subtitle:
                        outline_document.add_paragraph(document_subtitle, style="Subtitle")
                outline_document.add_heading("Video outline", level=1)
                for chapter, files in zip(chapter_data, chapter_files):
                        outline_document.add_heading(
                            f"Part {chapter['index']}: {chapter['title']}", level=2
                        )
                        outline_document.add_paragraph(
                            f"Timestamp: {format_chapter_timestamp(chapter['start'])}"
                        )
                        if chapter.get("summary"):
                            outline_document.add_paragraph(chapter["summary"], style="Intense Quote")
                        if files.get("slide_content"):
                            add_word_slide_content(outline_document, files["slide_content"], level=3)
                        if files["subparts"]:
                            for subpart_index, subpart in enumerate(files["subparts"], start=1):
                                if len(files["subparts"]) > 1:
                                    outline_document.add_heading(
                                        f"{chapter['index']}.{subpart_index} {subpart['title']} "
                                        f"({format_chapter_timestamp(subpart['start'])})",
                                        level=3,
                                    )
                                for point in subpart["points"]:
                                    outline_document.add_paragraph(
                                        point["text"],
                                        style="List Bullet 2",
                                    )
                                for scene in subpart["slides"]:
                                    outline_document.add_paragraph(
                                        f"Slide at {format_chapter_timestamp(export_slide_start(scene))}"
                                    )
                                    if scene["image"].is_file():
                                        try:
                                            outline_document.add_picture(str(scene["image"]), width=Inches(6.5))
                                        except UnrecognizedImageError:
                                            pass
                                outline_document.add_paragraph(subpart["transcript"] or "No spoken content.")
                        else:
                            outline_document.add_paragraph(
                                "No spoken content was available for this part.",
                                style="List Bullet 2",
                            )
                        supporting_heading = outline_document.add_heading(
                            "Picture and transcript",
                            level=3,
                        )
                        collapse_word_heading(supporting_heading)
                        image_path = files["image"]
                        if image_path.is_file():
                            try:
                                outline_document.add_picture(
                                    str(image_path), width=Inches(6.5)
                                )
                            except UnrecognizedImageError:
                                pass
                        outline_document.add_heading("Transcript", level=4)
                        outline_document.add_paragraph(
                            files["transcript"].read_text(encoding="utf-8").strip()
                            or "No transcript available for this part."
                        )
                if export_rtl:
                    make_word_rtl(outline_document)
                outline_document.save(str(temp_dir / "video_outline.docx"))
            if export_flags["include_scorm"]:
                (temp_dir / "scorm_api.js").write_text(
                        "window.addEventListener('load',()=>{"
                        "try{if(window.parent&&window.parent.API){window.parent.API.LMSInitialize('');"
                        "window.parent.API.LMSSetValue('cmi.core.lesson_status','completed');"
                        "window.parent.API.LMSCommit('');}}catch(e){console.warn('SCORM API unavailable',e);}});",
                        encoding="utf-8",
                )
                (temp_dir / "imsmanifest.xml").write_text(
                        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
                        "<manifest identifier=\"slidedec-video\" version=\"1.2\" "
                        "xmlns=\"http://www.imsproject.org/xsd/imscp_rootv1p1p2\" "
                        "xmlns:adlcp=\"http://www.adlnet.org/xsd/adlcp_rootv1p2\" "
                        "xmlns:xsi=\"http://www.w3.org/2001/XMLSchema-instance\" "
                        "xsi:schemaLocation=\"http://www.imsproject.org/xsd/imscp_rootv1p1p2 "
                        "http://www.imsglobal.org/xsd/imscp_rootv1p1p2.xsd "
                        "http://www.adlnet.org/xsd/adlcp_rootv1p2 "
                        "http://www.imsglobal.org/xsd/adlcp_rootv1p2.xsd\">"
                        "<organizations default=\"org1\"><organization identifier=\"org1\">"
                        f"<title>{html.escape(document_title)}</title><item identifier=\"item1\" "
                        "identifierref=\"resource1\"><title>Video lecture</title></item>"
                        "</organization></organizations><resources><resource identifier=\"resource1\" "
                        "type=\"webcontent\" adlcp:scormtype=\"sco\" href=\"index.html\">"
                        "<file href=\"index.html\"/><file href=\"scorm_api.js\"/>"
                        + "".join(
                            f"<file href=\"{html.escape(path.name)}\"/>"
                            for path in export_archive_paths(temp_dir, export_flags)
                            if path.suffix in {".jpg", ".mp4"}
                        )
                        + "</resource></resources></manifest>",
                        encoding="utf-8",
                )
            only_word = export_flags["include_word"] and not export_flags["include_pdf"]
            only_pdf = export_flags["include_pdf"] and not export_flags["include_word"]
            only_outline = export_flags["include_outline"] and not any(
                export_flags[name] for name in (
                    "include_word", "include_pdf", "include_webpage", "include_scorm",
                    "include_images", "include_transcripts", "include_clips", "include_section_clips",
                    "include_screenshot_transcript",
                )
            )
            no_extra_files = not any(
                export_flags[name] for name in (
                    "include_images", "include_transcripts", "include_clips",
                    "include_webpage", "include_outline", "include_scorm", "include_section_clips",
                    "include_screenshot_transcript",
                )
            )
            if no_extra_files and (only_word or only_pdf):
                document_name = "chapter_document.docx" if only_word else "chapter_document.pdf"
                requested_filename = str(options.get("export_filename", "")).strip()
                requested_filename = re.sub(r"[^A-Za-z0-9._-]+", "_", requested_filename).strip("._-")
                if requested_filename:
                    suffix = ".docx" if only_word else ".pdf"
                    direct_export_path = export_root / (
                        requested_filename if requested_filename.lower().endswith(suffix)
                        else requested_filename + suffix
                    )
                else:
                    direct_export_path = export_root / f"{export_title}_{'word' if only_word else 'pdf'}.{'docx' if only_word else 'pdf'}"
                shutil.copy2(temp_dir / document_name, direct_export_path)
            elif only_outline:
                requested_filename = str(options.get("export_filename", "")).strip()
                requested_filename = re.sub(r"[^A-Za-z0-9._-]+", "_", requested_filename).strip("._-")
                direct_export_path = export_root / (
                    (requested_filename if requested_filename.lower().endswith(".docx") else requested_filename + ".docx")
                    if requested_filename else f"{export_title}_outline.docx"
                )
                shutil.copy2(temp_dir / "video_outline.docx", direct_export_path)
            step("Packaging the selected documents and media")
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
                for file_path in export_archive_paths(temp_dir, export_flags):
                    archive.write(file_path, file_path.name)
            if on_artifacts:
                on_artifacts(temp_dir, export_archive_paths(temp_dir, export_flags), document_title)

        if direct_export_path is not None:
            return FileResponse(
                direct_export_path,
                media_type=(
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                    if direct_export_path.suffix == ".docx" else "application/pdf"
                ),
                filename=direct_export_path.name,
            )
        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=zip_path.name
        )
    except HTTPException:
        raise
    except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=500, detail=f"Chapter export failed: {error}")
    except Exception as error:
        error_type = type(error).__name__
        traceback.print_exc()
        raise HTTPException(
            status_code=500,
            detail=f"Chapter export failed unexpectedly ({error_type}): {error!r}"
        )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)