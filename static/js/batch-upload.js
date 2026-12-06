import { loadUploadedVideo } from './api-module.js';
import { openOptionsDialog } from './utils.js';

let pollTimer = null;

function statusBadge(status) {
    const labels = {
        queued: 'Queued',
        running: 'Processing',
        transcribing: 'Transcribing',
        chapters: 'Chapters',
        slides: 'Slides',
        completed: 'Ready',
        partial: 'Partial',
        failed: 'Failed',
    };
    return labels[status] || status;
}

function renderJobs(jobs, container, dialog) {
    container.replaceChildren();
    if (!jobs.length) {
        const empty = document.createElement('p');
        empty.textContent = 'No batch playlists uploaded yet.';
        container.append(empty);
        return;
    }
    jobs.forEach((job) => {
        const card = document.createElement('div');
        card.className = 'viz-box';
        const header = document.createElement('div');
        const title = document.createElement('strong');
        title.textContent = `${job.title} · ${statusBadge(job.status)} (${job.completed_items}/${job.total_items})`;
        header.append(title);
        card.append(header);

        const list = document.createElement('ol');
        (job.items || []).forEach((item) => {
            const li = document.createElement('li');
            const text = document.createElement('span');
            text.textContent = `${item.filename} — ${statusBadge(item.status)}: ${item.error_text || item.step_message} `;
            li.append(text);
            if (item.video_id) {
                const openBtn = document.createElement('button');
                openBtn.type = 'button';
                openBtn.className = 'btn btn-secondary';
                openBtn.textContent = 'Open lecture';
                openBtn.addEventListener('click', () => {
                    dialog.close();
                    loadUploadedVideo(item.video_id);
                });
                li.append(openBtn);
            }
            list.append(li);
        });
        card.append(list);
        container.append(card);
    });
}

export function initBatchUpload() {
    const openBtn = document.getElementById('openBatchUploadBtn');
    const dialog = document.getElementById('batchUploadDialog');
    const startBtn = document.getElementById('startBatchUploadBtn');
    const refreshBtn = document.getElementById('refreshBatchJobsBtn');
    const statusEl = document.getElementById('batchUploadStatus');
    const listEl = document.getElementById('batchJobsList');
    if (!openBtn || !dialog || !startBtn || !listEl) return;

    const refresh = async () => {
        try {
            const res = await fetch('/api/batch/jobs');
            const jobs = await res.json();
            if (!res.ok) throw new Error(jobs.detail || 'Could not load batch queue.');
            renderJobs(jobs, listEl, dialog);
            const hasRunning = jobs.some((j) => j.status === 'queued' || j.status === 'running');
            if (hasRunning && !pollTimer) {
                pollTimer = setInterval(refresh, 4000);
            } else if (!hasRunning && pollTimer) {
                clearInterval(pollTimer);
                pollTimer = null;
            }
        } catch (err) {
            if (statusEl) statusEl.textContent = err.message;
        }
    };

    openBtn.addEventListener('click', () => {
        document.getElementById('extraOptionsMenu')?.removeAttribute('open');
        openOptionsDialog(dialog);
        refresh();
    });

    dialog.addEventListener('close', () => {
        if (pollTimer) {
            clearInterval(pollTimer);
            pollTimer = null;
        }
    });

    refreshBtn?.addEventListener('click', refresh);

    startBtn.addEventListener('click', async () => {
        const filesInput = document.getElementById('batchFilesInput');
        const files = Array.from(filesInput?.files || []);
        if (!files.length) {
            if (statusEl) statusEl.textContent = 'Choose 1 or more video files first.';
            return;
        }
        startBtn.disabled = true;
        if (statusEl) statusEl.textContent = `Uploading ${files.length} video(s) into queue...`;
        try {
            const form = new FormData();
            files.forEach((file) => form.append('files', file));
            form.append('title', document.getElementById('batchTitle')?.value || 'Lecture Playlist');
            form.append('transcribe_model', document.getElementById('transcriptModel')?.value || '');
            form.append('auto_chapters', String(Boolean(document.getElementById('batchAutoChapters')?.checked)));
            form.append('auto_detect_slides', String(Boolean(document.getElementById('batchAutoSlides')?.checked)));
            form.append('auto_highlight', document.getElementById('batchAutoHighlight')?.value || 'none');

            const res = await fetch('/api/batch/upload', { method: 'POST', body: form });
            const data = await res.json();
            if (!res.ok) throw new Error(data.detail || 'Batch upload failed.');
            if (statusEl) statusEl.textContent = `Queued ${data.total_items} video(s) in "${data.title}". Processing sequentially in background.`;
            if (filesInput) filesInput.value = '';
            await refresh();
        } catch (err) {
            if (statusEl) statusEl.textContent = err.message;
        } finally {
            startBtn.disabled = false;
        }
    });
}
