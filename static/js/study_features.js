// study_features.js - AI Flashcards (spaced repetition) & Export Study Pack PDF

import { state } from './main.js';

const FLASH_API = '/api/flashcards';
let deck = [];
let deckStats = { total: 0, new: 0, review: 0, mastered: 0 };
let activeIndex = 0;
let answerRevealed = false;
let chaptersCache = { videoId: null, chapters: [] };

const $ = (id) => document.getElementById(id);

function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
        if (key === 'class') node.className = value;
        else if (key === 'text') node.textContent = value;
        else node.setAttribute(key, value);
    }
    for (const child of children) node.append(child);
    return node;
}

function setStatus(text, kind = '') {
    const node = $('flashcardsStatus');
    if (!node) return;
    node.textContent = text;
    node.className = `quiz-status ${kind}`.trim();
}

function clockToSeconds(clock) {
    return String(clock || '00:00')
        .split(':')
        .reduce((total, part) => total * 60 + (Number(part) || 0), 0);
}

function seekTo(clock) {
    const player = $('videoPlayer');
    if (!player) return;
    player.currentTime = clockToSeconds(clock);
    player.play().catch(() => {});
}

async function request(url, options = {}) {
    const res = await fetch(url, options);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
        throw new Error(typeof data.detail === 'string' ? data.detail : `Request failed (${res.status})`);
    }
    return data;
}

async function loadChapters(videoId) {
    if (!videoId) return [];
    if (chaptersCache.videoId === videoId) return chaptersCache.chapters;
    try {
        const res = await fetch(`/static/summaries/${encodeURIComponent(videoId)}.json`);
        chaptersCache = { videoId, chapters: res.ok ? await res.json() : [] };
    } catch {
        chaptersCache = { videoId, chapters: [] };
    }
    return chaptersCache.chapters;
}

async function refreshFlashcardScopes() {
    const select = $('flashcardSource');
    if (!select) return;
    const prev = select.value;
    select.replaceChildren(
        el('option', { value: 'weak_chapters', text: 'Weak chapters from latest quiz' }),
        el('option', { value: 'full', text: 'Full lecture' })
    );
    const videoId = state.currentVideoId;
    if (!videoId) return;
    const chapters = await loadChapters(videoId);
    chapters.forEach((ch, idx) => {
        if (ch.skipped) return;
        select.append(el('option', { value: `chapter:${idx}`, text: `${ch.timestamp} · ${ch.title}` }));
    });
    if ([...select.options].some((o) => o.value === prev)) {
        select.value = prev;
    }
}

async function loadDeck() {
    const videoId = state.currentVideoId;
    if (!videoId) {
        deck = [];
        deckStats = { total: 0, new: 0, review: 0, mastered: 0 };
        renderDeck();
        return;
    }
    try {
        const data = await request(`${FLASH_API}/${encodeURIComponent(videoId)}`);
        deck = data.cards || [];
        deckStats = data.stats || { total: deck.length, new: 0, review: 0, mastered: 0 };
        if (activeIndex >= deck.length) activeIndex = 0;
        answerRevealed = false;
        renderDeck();
    } catch (err) {
        setStatus(err.message, 'error');
    }
}

async function generateFlashcards() {
    const videoId = state.currentVideoId;
    if (!videoId) {
        setStatus('Open a video first.', 'error');
        return;
    }
    const btn = $('generateFlashcardsBtn');
    const sourceVal = $('flashcardSource')?.value || 'full';
    const count = Number($('flashcardCount')?.value) || 8;
    const body = { video_id: videoId, count };
    if (sourceVal.startsWith('chapter:')) {
        body.source = 'chapter';
        body.chapter_index = Number(sourceVal.split(':')[1]);
    } else {
        body.source = sourceVal;
    }

    if (btn) btn.disabled = true;
    setStatus('Generating flashcards...');
    try {
        const data = await request(`${FLASH_API}/generate`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        deck = data.cards || [];
        deckStats = data.stats || deckStats;
        activeIndex = 0;
        answerRevealed = false;
        renderDeck();
        setStatus(`Added ${data.created} flashcards (${deckStats.total} total).`);
    } catch (err) {
        setStatus(err.message, 'error');
    } finally {
        if (btn) btn.disabled = false;
    }
}

async function markCardStatus(cardId, status) {
    try {
        const data = await request(`${FLASH_API}/${encodeURIComponent(cardId)}/status`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ status }),
        });
        const idx = deck.findIndex((c) => c.id === cardId);
        if (idx !== -1 && data.card) {
            deck[idx] = data.card;
        }
        deckStats = data.stats || deckStats;
        answerRevealed = false;
        if (deck.length > 1) {
            activeIndex = (activeIndex + 1) % deck.length;
        }
        renderDeck();
    } catch (err) {
        setStatus(err.message, 'error');
    }
}

async function clearDeck() {
    const videoId = state.currentVideoId;
    if (!videoId || !deck.length) return;
    if (!window.confirm('Clear all flashcards for this lecture?')) return;
    try {
        await request(`${FLASH_API}/video/${encodeURIComponent(videoId)}`, { method: 'DELETE' });
        deck = [];
        deckStats = { total: 0, new: 0, review: 0, mastered: 0 };
        activeIndex = 0;
        renderDeck();
        setStatus('Flashcard deck cleared.');
    } catch (err) {
        setStatus(err.message, 'error');
    }
}

function statusBadge(status) {
    if (status === 'mastered') return el('span', { class: 'badge badge-green', text: 'Got it' });
    if (status === 'review') return el('span', { class: 'badge badge-red', text: 'Review again' });
    return el('span', { class: 'badge badge-grey', text: 'New' });
}

function renderDeck() {
    const container = $('flashcardsContainer');
    if (!container) return;
    container.replaceChildren();

    const clearBtn = $('clearFlashcardsBtn');
    if (clearBtn) clearBtn.disabled = deck.length === 0;

    if (!deck.length) {
        container.append(
            el('p', {
                class: 'viz-muted',
                text: 'No flashcards yet. Pick weak chapters (after a quiz), a specific chapter, or the full lecture and click Generate flashcards.',
            })
        );
        return;
    }

    const masteryPct = deckStats.total ? Math.round((deckStats.mastered / deckStats.total) * 100) : 0;
    const statsBox = el('div', { class: 'viz-box' }, [
        el('strong', {
            text: `Deck progress: ${deckStats.mastered}/${deckStats.total} mastered (${masteryPct}%) · ${deckStats.review} to review · ${deckStats.new} new`,
        }),
        el('div', { class: 'viz-track', style: 'margin-top:6px;' }, [
            el('div', { class: 'viz-fill viz-bar-green', style: `width:${masteryPct}%` }),
        ]),
    ]);
    container.append(statsBox);

    const card = deck[activeIndex] || deck[0];
    const cardBox = el('div', { class: 'flashcard-stage' });
    const headerRow = el('div', { class: 'flashcard-meta' }, [
        el('span', { text: `Card ${activeIndex + 1} of ${deck.length}` }),
        el('span', { text: card.chapter_title ? ` · ${card.chapter_title}` : '' }),
        statusBadge(card.status),
    ]);
    cardBox.append(headerRow);

    cardBox.append(el('div', { class: 'flashcard-front', text: card.front }));

    if (answerRevealed) {
        cardBox.append(el('div', { class: 'flashcard-back', text: card.back }));
    } else {
        const revealBtn = el('button', { class: 'btn btn-secondary', type: 'button', text: 'Show answer' });
        revealBtn.addEventListener('click', () => {
            answerRevealed = true;
            renderDeck();
        });
        cardBox.append(revealBtn);
    }

    const actions = el('div', { class: 'flashcard-actions' });
    const watchBtn = el('button', {
        class: 'btn btn-secondary',
        type: 'button',
        text: `Watch at ${card.source_timestamp}`,
    });
    watchBtn.addEventListener('click', () => seekTo(card.source_timestamp));

    const gotItBtn = el('button', {
        class: 'btn btn-primary',
        type: 'button',
        text: 'Got it ✓',
    });
    gotItBtn.addEventListener('click', () => markCardStatus(card.id, 'mastered'));

    const reviewBtn = el('button', {
        class: 'btn btn-secondary',
        type: 'button',
        text: 'Review again ↻',
    });
    reviewBtn.addEventListener('click', () => markCardStatus(card.id, 'review'));

    actions.append(watchBtn, reviewBtn, gotItBtn);
    cardBox.append(actions);

    const nav = el('div', { class: 'flashcard-nav' });
    const prevBtn = el('button', { class: 'btn btn-secondary', type: 'button', text: '← Previous' });
    prevBtn.addEventListener('click', () => {
        activeIndex = (activeIndex - 1 + deck.length) % deck.length;
        answerRevealed = false;
        renderDeck();
    });
    const nextBtn = el('button', { class: 'btn btn-secondary', type: 'button', text: 'Next →' });
    nextBtn.addEventListener('click', () => {
        activeIndex = (activeIndex + 1) % deck.length;
        answerRevealed = false;
        renderDeck();
    });
    nav.append(prevBtn, nextBtn);
    cardBox.append(nav);
    container.append(cardBox);

    // Compact list below for quick jumping
    const listBox = el('div', { class: 'viz-box' });
    listBox.append(el('strong', { text: 'All cards in this deck' }));
    deck.forEach((c, idx) => {
        const row = el('div', { class: `flashcard-list-row${idx === activeIndex ? ' active' : ''}` });
        const titleBtn = el('button', {
            class: 'quiz-source',
            type: 'button',
            text: `${idx + 1}. [${c.source_timestamp}] ${c.front}`,
        });
        titleBtn.addEventListener('click', () => {
            activeIndex = idx;
            answerRevealed = false;
            renderDeck();
        });
        row.append(titleBtn, statusBadge(c.status));
        listBox.append(row);
    });
    container.append(listBox);
}

export async function downloadStudyPackPdf() {
    const videoId = state.currentVideoId;
    if (!videoId) {
        setStatus('Open a video first.', 'error');
        return;
    }
    setStatus('Building Study Pack PDF...');
    try {
        const data = await request(`/api/study-pack/${encodeURIComponent(videoId)}/pdf?format=base64`);
        const b64 = data.data_base64 || '';
        if (!b64) {
            throw new Error('Generated PDF was empty.');
        }
        const binary = atob(b64);
        const bytes = new Uint8Array(binary.length);
        for (let i = 0; i < binary.length; i++) {
            bytes[i] = binary.charCodeAt(i);
        }
        const blob = new Blob([bytes], { type: 'application/pdf' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = data.filename || `StudyPack_${videoId}.pdf`;
        document.body.append(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 5000);
        setStatus('Study Pack PDF downloaded.');
    } catch (err) {
        setStatus(err.message, 'error');
    }
}

function addStyles() {
    const style = document.createElement('style');
    style.textContent = `
.flashcard-stage { border: 1px solid rgba(128,128,128,0.35); border-radius: 10px; padding: 14px; margin: 10px 0; }
.flashcard-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 13px; opacity: 0.85; margin-bottom: 10px; }
.flashcard-front { font-size: 16px; font-weight: 600; margin-bottom: 12px; line-height: 1.45; }
.flashcard-back { padding: 10px 12px; border-left: 3px solid #388bfd; background: rgba(56,139,253,0.1); border-radius: 6px; margin-bottom: 12px; line-height: 1.5; }
.flashcard-actions, .flashcard-nav { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
.flashcard-list-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; padding: 5px 6px; border-radius: 6px; }
.flashcard-list-row.active { background: rgba(56,139,253,0.12); }
`;
    document.head.append(style);
}

function init() {
    addStyles();
    $('generateFlashcardsBtn')?.addEventListener('click', generateFlashcards);
    $('clearFlashcardsBtn')?.addEventListener('click', clearDeck);
    $('exportStudyPackBtn')?.addEventListener('click', downloadStudyPackPdf);
    $('exportStudyPackFromNotesBtn')?.addEventListener('click', downloadStudyPackPdf);

    document.querySelector('.tab-btn[data-tab="flashcards"]')?.addEventListener('click', () => {
        refreshFlashcardScopes();
        loadDeck();
    });

    const player = $('videoPlayer');
    let lastVid = null;
    if (player) {
        player.addEventListener('loadedmetadata', () => {
            if (state.currentVideoId && state.currentVideoId !== lastVid) {
                lastVid = state.currentVideoId;
                refreshFlashcardScopes();
                loadDeck();
            }
        });
    }
}

init();
