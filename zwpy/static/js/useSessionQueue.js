// @ts-check
import { useEffect, useRef, useState } from "preact/hooks";
import { api } from "./api.js";
import { flushEventQueue, prefetchAudioUrls, showToast, submitEvent, uuid4 } from "./state.js";

const INTRA_DAY_REQUEUE_MAX_MS = 20 * 60 * 1000; // Re-queue learning/relearning cards due within 20 min
const AUDIO_PREFETCH_AHEAD = 4;

export function formatCountdown(ms) {
  const totalSec = Math.max(0, Math.ceil(ms / 1000));
  const mins = Math.floor(totalSec / 60);
  const secs = totalSec % 60;
  return `${mins}:${String(secs).padStart(2, "0")}`;
}

function popNextCard(dueQ, newQ, learnQ, now) {
  const readyLearnIdx = learnQ.findIndex((item) => item.dueAtMs <= now);
  if (readyLearnIdx >= 0) {
    const item = learnQ[readyLearnIdx];
    return {
      entry: { card: item.card, source: /** @type {"learning"} */ ("learning") },
      dueQ,
      newQ,
      learnQ: learnQ.filter((_, i) => i !== readyLearnIdx),
    };
  }
  if (dueQ.length > 0) {
    return {
      entry: { card: dueQ[0], source: /** @type {"due"} */ ("due") },
      dueQ: dueQ.slice(1),
      newQ,
      learnQ,
    };
  }
  if (newQ.length > 0) {
    return {
      entry: { card: newQ[0], source: /** @type {"new"} */ ("new") },
      dueQ,
      newQ: newQ.slice(1),
      learnQ,
    };
  }
  return { entry: null, dueQ, newQ, learnQ };
}

/**
 * Unified full-day SRS session state machine shared by StudyView and StrokeView:
 * - Downloads the entire day's due + new cards (no visible "next batch" concept)
 * - Due cards form a circular queue (Skip rotates to the end of dueQueue)
 * - New cards are presented strictly in order after due cards (no skipping)
 * - Intra-day Learning/Relearning cards (<= 20m) automatically re-enter the session
 */
export function useSessionQueue({
  skill,
  eventType = "srs_review",
  trackId = "",
  stage = "",
  onCardAdvance = null,
}) {
  const [dueQueue, setDueQueue] = useState(/** @type {any[]} */ ([]));
  const [newQueue, setNewQueue] = useState(/** @type {any[]} */ ([]));
  const [learningQueue, setLearningQueue] = useState(
    /** @type {Array<{ card: any, dueAtMs: number }>} */ ([])
  );
  const [activeEntry, setActiveEntry] = useState(
    /** @type {{ card: any, source: "due" | "learning" | "new" } | null} */ (null)
  );
  const [completedToday, setCompletedToday] = useState(0);
  const [showFamiliarButton, setShowFamiliarButton] = useState(true);
  const [loading, setLoading] = useState(true);
  const [backfilling, setBackfilling] = useState(false);
  const [cardStartedAt, setCardStartedAt] = useState(Date.now());
  const [undoStack, setUndoStack] = useState(/** @type {any[]} */ ([]));
  const [nowMs, setNowMs] = useState(Date.now());

  const retractedIdsRef = useRef(new Set());
  const sessionSeqRef = useRef(0);
  const activeEntryRef = useRef(activeEntry);
  const dueQueueRef = useRef(dueQueue);
  const newQueueRef = useRef(newQueue);
  const learningQueueRef = useRef(learningQueue);
  const retiredKeysRef = useRef(new Set());
  const needsBackfillRef = useRef(false);

  activeEntryRef.current = activeEntry;
  dueQueueRef.current = dueQueue;
  newQueueRef.current = newQueue;
  learningQueueRef.current = learningQueue;

  async function loadSession(tid = trackId, stg = stage) {
    const seq = ++sessionSeqRef.current;
    setLoading(true);
    try {
      await flushEventQueue();
      const data = await api.getSession({ skill, trackId: tid, stage: stg });
      if (seq !== sessionSeqRef.current) return;
      const fetched = data.cards || [];
      const fetchedLearning = data.learning_cards || [];
      const now = Date.now();
      const initialDue = [];
      const initialNew = [];
      /** @type {Array<{ card: any, dueAtMs: number }>} */
      const initialLearning = [];
      const seenLearningKeys = new Set();

      for (const c of fetched) {
        if (c.queue_bucket === "new") {
          initialNew.push(c);
          continue;
        }
        const isActiveLearning =
          !c.state?.prior_familiarity &&
          (c.state?.fsrs_state === "learning" || c.state?.fsrs_state === "relearning");
        if (isActiveLearning) {
          const parsedDue = c.state?.effective_due_at ? Date.parse(c.state.effective_due_at) : NaN;
          const dueAtMs = Number.isNaN(parsedDue) ? now : Math.min(parsedDue, now);
          initialLearning.push({ card: c, dueAtMs });
          seenLearningKeys.add(c.concept_key);
        } else {
          initialDue.push(c);
        }
      }

      for (const c of fetchedLearning) {
        if (seenLearningKeys.has(c.concept_key)) continue;
        const parsedDue = c.state?.effective_due_at ? Date.parse(c.state.effective_due_at) : NaN;
        const dueAtMs = Number.isNaN(parsedDue) ? now : parsedDue;
        initialLearning.push({ card: c, dueAtMs });
        seenLearningKeys.add(c.concept_key);
      }

      initialLearning.sort((a, b) => a.dueAtMs - b.dueAtMs);

      const next = popNextCard(initialDue, initialNew, initialLearning, now);
      setActiveEntry(next.entry);
      setDueQueue(next.dueQ);
      setNewQueue(next.newQ);
      setLearningQueue(next.learnQ);
      setNowMs(now);
      setCompletedToday(data.counts?.completed_today ?? 0);
      setShowFamiliarButton(data.settings?.show_familiar_button !== false);
      setCardStartedAt(now);
      setUndoStack([]);
      setBackfilling(false);
      retractedIdsRef.current.clear();
      retiredKeysRef.current.clear();
      needsBackfillRef.current = false;
    } catch (err) {
      showToast(`Could not load session: ${err.message}`);
    } finally {
      if (seq === sessionSeqRef.current) setLoading(false);
    }
  }

  useEffect(() => {
    loadSession(trackId, stage);
  }, [skill, trackId, stage]);

  // Client-side lookahead audio prefetch for current + next N cards
  useEffect(() => {
    const urls = [];
    if (activeEntry?.card?.audio_url) urls.push(activeEntry.card.audio_url);
    const upcoming = [...dueQueue, ...newQueue];
    for (let i = 0; i < Math.min(upcoming.length, AUDIO_PREFETCH_AHEAD); i++) {
      if (upcoming[i]?.audio_url) urls.push(upcoming[i].audio_url);
    }
    for (let i = 0; i < Math.min(learningQueue.length, 2); i++) {
      if (learningQueue[i]?.card?.audio_url) urls.push(learningQueue[i].card.audio_url);
    }
    prefetchAudioUrls(urls);
  }, [activeEntry, dueQueue, newQueue, learningQueue]);

  // 1-second tick only while intra-day learning cards are pending
  useEffect(() => {
    if (!learningQueue.length) return;
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, [learningQueue.length]);

  // Auto-surface a waiting intra-day learning card once due (only when idle between cards)
  useEffect(() => {
    if (loading || activeEntry || !learningQueue.length) return;
    const next = learningQueue[0];
    if (next.dueAtMs <= nowMs) {
      setLearningQueue((q) => q.slice(1));
      setActiveEntry({ card: next.card, source: "learning" });
      setCardStartedAt(Date.now());
      if (onCardAdvance) onCardAdvance(next.card, { fromUserGesture: false });
    }
  }, [loading, activeEntry, learningQueue, nowMs]);

  function reviewNextLearningEarly() {
    if (!learningQueue.length) return;
    const [next, ...rest] = learningQueue;
    setLearningQueue(rest);
    setActiveEntry({ card: next.card, source: "learning" });
    setCardStartedAt(Date.now());
    if (onCardAdvance) onCardAdvance(next.card, { fromUserGesture: true });
  }

  function skipCard() {
    if (!activeEntry) return false;
    if (activeEntry.source === "new") {
      showToast("New cards are studied in order");
      return false;
    }
    const now = Date.now();
    const skippedCard = activeEntry.card;
    const readyLearnIdx = learningQueue.findIndex(
      (item) => item.card.concept_key !== skippedCard.concept_key && item.dueAtMs <= now
    );
    if (readyLearnIdx < 0 && dueQueue.length === 0) {
      showToast("Only 1 due card left");
      return false;
    }

    // Circular rotation: push skipped due card to the back of dueQueue (no SRS event logged)
    const rotatedDue = [...dueQueue, skippedCard];
    const next = popNextCard(rotatedDue, newQueue, learningQueue, now);
    setActiveEntry(next.entry);
    setDueQueue(next.dueQ);
    setNewQueue(next.newQ);
    setLearningQueue(next.learnQ);
    setCardStartedAt(now);
    if (onCardAdvance && next.entry?.card) {
      onCardAdvance(next.entry.card, { fromUserGesture: true });
    }
    showToast(`Skipped "${skippedCard.simplified || skippedCard.char}" → end of due queue`);
    return true;
  }

  async function gradeCard(outcome, { promptType = null, meta = undefined } = {}) {
    if (!activeEntry) return null;
    const gradedCard = activeEntry.card;
    const prevSource = activeEntry.source;
    const eventId = uuid4();
    const durationMs = Math.min(120000, Date.now() - cardStartedAt);
    const isRetire = outcome === "retired";
    const isRetiringNew = isRetire && prevSource === "new";
    const isFamiliar = outcome === "familiar";
    const seqAtSubmit = sessionSeqRef.current;

    const sourceTextId = gradedCard.sentence?.text_id || null;
    const ev = isRetire
      ? {
          event_id: eventId,
          concept_key: gradedCard.concept_key,
          skill,
          event_type: "manual_status",
          prompt_type: promptType || gradedCard.prompt_type,
          outcome: "retired",
          ...(sourceTextId ? { source_text_id: sourceTextId } : {}),
          duration_ms: durationMs,
          ...(meta ? { meta } : {}),
        }
      : {
          event_id: eventId,
          concept_key: gradedCard.concept_key,
          skill,
          event_type: eventType,
          prompt_type: promptType || gradedCard.prompt_type,
          outcome,
          ...(sourceTextId ? { source_text_id: sourceTextId } : {}),
          duration_ms: durationMs,
          ...(meta ? { meta } : {}),
        };

    const now = Date.now();
    const previewNextState = gradedCard.button_previews?.[outcome]?.next_state;
    const didFinishCard =
      isRetire ||
      isFamiliar ||
      previewNextState === "review" ||
      (!previewNextState && outcome !== "again");

    setUndoStack((s) => [
      ...s.slice(-15),
      {
        eventId,
        conceptKey: gradedCard.concept_key,
        skill,
        prevEntry: activeEntry,
        prevDueQueue: dueQueue,
        prevNewQueue: newQueue,
        prevLearningQueue: learningQueue,
        didFinishCard,
      },
    ]);

    const next = popNextCard(dueQueue, newQueue, learningQueue, now);
    setActiveEntry(next.entry);
    setDueQueue(next.dueQ);
    setNewQueue(next.newQ);
    setLearningQueue(next.learnQ);
    if (didFinishCard) setCompletedToday((n) => n + 1);
    if (isRetiringNew) {
      retiredKeysRef.current.add(gradedCard.concept_key);
      needsBackfillRef.current = true;
      if (!next.entry) setBackfilling(true);
    }
    setCardStartedAt(now);
    if (onCardAdvance && next.entry?.card) {
      onCardAdvance(next.entry.card, { fromUserGesture: true });
    }

    async function backfillNewCards() {
      try {
        const fresh = await api.getSession({ skill, trackId, stage });
        if (seqAtSubmit !== sessionSeqRef.current || retractedIdsRef.current.has(eventId)) {
          return;
        }
        const seen = new Set(retiredKeysRef.current);
        if (activeEntryRef.current?.card?.concept_key) {
          seen.add(activeEntryRef.current.card.concept_key);
        }
        for (const c of dueQueueRef.current) seen.add(c.concept_key);
        for (const c of newQueueRef.current) seen.add(c.concept_key);
        for (const item of learningQueueRef.current) seen.add(item.card.concept_key);

        const replacements = (fresh.cards || []).filter(
          (c) => c.queue_bucket === "new" && !seen.has(c.concept_key)
        );
        if (replacements.length > 0) {
          if (!activeEntryRef.current) {
            const [first, ...rest] = replacements;
            setActiveEntry({ card: first, source: "new" });
            setNewQueue((q) => [...q, ...rest]);
            setCardStartedAt(Date.now());
            if (onCardAdvance) onCardAdvance(first, { fromUserGesture: false });
          } else {
            setNewQueue((q) => {
              const existing = new Set(q.map((c) => c.concept_key));
              const toAdd = replacements.filter((c) => !existing.has(c.concept_key));
              return toAdd.length ? [...q, ...toAdd] : q;
            });
          }
        }
        needsBackfillRef.current = false;
      } catch {
        // Keep needsBackfillRef true so next online submit retries backfill
      } finally {
        if (seqAtSubmit === sessionSeqRef.current) setBackfilling(false);
      }
    }

    const res = await submitEvent(ev);
    if (seqAtSubmit !== sessionSeqRef.current) return res;
    if (retractedIdsRef.current.has(eventId)) {
      if (isRetiringNew) setBackfilling(false);
      return res;
    }

    const updated = res.updated?.[0];
    const display = gradedCard.title || gradedCard.simplified || gradedCard.char || "";
    if (isRetire) {
      showToast(`Retired "${display}" (known, off SRS)`);
      if (res.ok && needsBackfillRef.current) {
        await backfillNewCards();
      } else if (isRetiringNew) {
        setBackfilling(false);
      }
      return res;
    }

    if (res.ok && needsBackfillRef.current) {
      backfillNewCards();
    }

    if (isFamiliar) {
      const newStab = updated?.card?.stability;
      showToast(
        newStab
          ? `Marked "${display}" Familiar → ${Math.round(newStab)}d`
          : `Marked "${display}" Familiar`
      );
      return res;
    }

    if (gradedCard.state?.prior_familiarity && (outcome === "good" || outcome === "easy")) {
      const newStab = updated?.card?.stability;
      if (newStab) {
        showToast(`Fast-tracked "${display}" → ${Math.round(newStab)}d`);
      }
    }

    // Re-queue intra-day Learning / Relearning cards back into this session
    const uCard = updated?.card;
    if (
      uCard &&
      (uCard.fsrs_state === "learning" || uCard.fsrs_state === "relearning") &&
      uCard.effective_due_at
    ) {
      const dueAtMs = Date.parse(uCard.effective_due_at);
      if (!Number.isNaN(dueAtMs) && dueAtMs - Date.now() <= INTRA_DAY_REQUEUE_MAX_MS) {
        const refreshedCard = {
          ...gradedCard,
          queue_bucket: "due",
          state: {
            ...gradedCard.state,
            ...(updated.state || {}),
            ...uCard,
          },
          button_previews: updated.button_previews || gradedCard.button_previews,
          _requeued: true,
        };
        setLearningQueue((q) => {
          const filtered = q.filter((item) => item.card.concept_key !== gradedCard.concept_key);
          return [...filtered, { card: refreshedCard, dueAtMs }].sort(
            (a, b) => a.dueAtMs - b.dueAtMs
          );
        });
        setNowMs(Date.now());
      }
    }

    return res;
  }

  async function undoLast() {
    if (!undoStack.length) {
      showToast("Nothing to undo");
      return null;
    }
    const last = undoStack[undoStack.length - 1];
    retractedIdsRef.current.add(last.eventId);
    retiredKeysRef.current.delete(last.conceptKey);
    setBackfilling(false);
    setUndoStack((s) => s.slice(0, -1));
    setDueQueue(last.prevDueQueue || []);
    setNewQueue(last.prevNewQueue || []);
    setLearningQueue(
      (last.prevLearningQueue || []).filter((item) => item.card.concept_key !== last.conceptKey)
    );
    setActiveEntry(last.prevEntry);
    if (last.didFinishCard) setCompletedToday((n) => Math.max(0, n - 1));
    setCardStartedAt(Date.now());
    await submitEvent({
      concept_key: last.conceptKey,
      skill: last.skill,
      event_type: "retract",
      retracted_event_id: last.eventId,
      outcome: "undo",
    });
    showToast("Undid last review");
    return last;
  }

  // Mutually exclusive bucket counts: every active/queued card lives in Due, Learning, or New
  const dueRemaining = dueQueue.length + (activeEntry && activeEntry.source === "due" ? 1 : 0);
  const learningRemaining =
    learningQueue.length + (activeEntry && activeEntry.source === "learning" ? 1 : 0);
  const newRemaining = newQueue.length + (activeEntry && activeEntry.source === "new" ? 1 : 0);
  const canSkip = Boolean(
    activeEntry &&
      activeEntry.source !== "new" &&
      (dueQueue.length > 0 || learningQueue.some((item) => item.dueAtMs <= nowMs))
  );
  const nextLearningWaitMs = learningQueue.length ? learningQueue[0].dueAtMs - nowMs : 0;

  return {
    card: activeEntry?.card || null,
    activeEntry,
    learningQueue,
    completedToday,
    dueRemaining,
    learningRemaining,
    newRemaining,
    canSkip,
    showFamiliarButton,
    loading: loading || (backfilling && !activeEntry),
    undoStack,
    nextLearningWaitMs,
    loadSession,
    gradeCard,
    skipCard,
    undoLast,
    reviewNextLearningEarly,
  };
}
