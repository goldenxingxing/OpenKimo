import { create } from "zustand";

import {
  type QueueState,
  type QueuedItem,
  enqueueTo,
  forgetSession,
  initialQueueState,
  requeueFrontTo,
  selectSession,
  withActiveQueue,
} from "./queue-state";

function newItemId(): string {
  // crypto.randomUUID is only exposed in secure contexts; plain-HTTP LAN
  // deployments still need queue item ids.
  return globalThis.crypto?.randomUUID?.() ?? `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

export type { QueuedItem };

type QueueStore = QueueState & {
  /** Switch which session's queue every other method acts on. */
  setActiveSession: (sessionId: string) => void;
  enqueue: (text: string) => void;
  /** Put a message back at the head of the queue, as when the server refused it. */
  requeueFront: (text: string) => void;
  /** Append to a specific session's queue (the active session may have moved on). */
  enqueueFor: (sessionId: string, text: string) => void;
  /** Put a message back at the head of a specific session's queue. */
  requeueFrontFor: (sessionId: string, text: string) => void;
  removeFromQueue: (id: string) => void;
  editQueueItem: (id: string, text: string) => void;
  moveQueueItemUp: (id: string) => void;
  dequeue: () => QueuedItem | undefined;
  clearQueue: () => void;
  forgetSessionQueue: (sessionId: string) => void;
};

export const useQueueStore = create<QueueStore>((set, get) => ({
  ...initialQueueState,
  setActiveSession: (sessionId) => set((s) => selectSession(s, sessionId)),
  enqueue: (text) =>
    set((s) =>
      withActiveQueue(s, (queue) => [...queue, { id: newItemId(), text }]),
    ),
  requeueFront: (text) =>
    set((s) =>
      withActiveQueue(s, (queue) => [{ id: newItemId(), text }, ...queue]),
    ),
  enqueueFor: (sessionId, text) =>
    set((s) => enqueueTo(s, sessionId, { id: newItemId(), text })),
  requeueFrontFor: (sessionId, text) =>
    set((s) => requeueFrontTo(s, sessionId, { id: newItemId(), text })),
  removeFromQueue: (id) =>
    set((s) => withActiveQueue(s, (queue) => queue.filter((q) => q.id !== id))),
  editQueueItem: (id, text) =>
    set((s) =>
      withActiveQueue(s, (queue) =>
        queue.map((q) => (q.id === id ? { ...q, text } : q)),
      ),
    ),
  moveQueueItemUp: (id) =>
    set((s) =>
      withActiveQueue(s, (queue) => {
        const idx = queue.findIndex((q) => q.id === id);
        if (idx <= 0) return queue;
        const next = [...queue];
        [next[idx - 1], next[idx]] = [next[idx], next[idx - 1]];
        return next;
      }),
    ),
  dequeue: () => {
    const [first] = get().queue;
    if (!first) return undefined;
    set((s) => withActiveQueue(s, (queue) => queue.slice(1)));
    return first;
  },
  clearQueue: () => set((s) => withActiveQueue(s, () => [])),
  forgetSessionQueue: (sessionId) => set((s) => forgetSession(s, sessionId)),
}));
