export type AnswerCommandResult = {
  id: string;
  status: "pending" | "completed" | "rejected" | "failed";
  message?: string;
};

export type AnswerDraft = {
  editing: boolean;
  value: string;
  remember: boolean;
  pending: { id: string | null; value: string; remember: boolean } | null;
  error: string | null;
  notice: string | null;
};

export type AnswerEvent =
  | { type: "edit"; saved: string }
  | { type: "value"; value: string }
  | { type: "remember"; value: boolean }
  | { type: "submit" }
  | { type: "queued"; id: string }
  | { type: "failed"; message: string }
  | { type: "confirmed"; saved: string }
  | { type: "cancel"; saved: string };

export function createAnswerDraft(saved: string): AnswerDraft {
  return { editing: !saved, value: saved, remember: false, pending: null, error: null, notice: null };
}

export function updateAnswerDraft(state: AnswerDraft, event: AnswerEvent): AnswerDraft {
  switch (event.type) {
    case "edit":
      return state.editing ? state : { ...createAnswerDraft(event.saved), editing: true };
    case "value":
      return { ...state, value: event.value, error: null, notice: null };
    case "remember":
      return { ...state, remember: event.value, error: null, notice: null };
    case "submit":
      return state.pending ? state : { ...state, pending: { id: null, value: state.value, remember: state.remember }, error: null, notice: null };
    case "queued":
      return state.pending ? { ...state, pending: { ...state.pending, id: event.id } } : state;
    case "failed":
      return { ...state, editing: true, pending: null, error: event.message, notice: null };
    case "confirmed": {
      if (!state.pending) return state;
      // A later draft belongs to the user even when the earlier save succeeds.
      const changed = state.value !== state.pending.value || state.remember !== state.pending.remember;
      return { ...state, editing: changed, value: changed ? state.value : event.saved,
        remember: changed ? state.remember : false, pending: null, error: null,
        notice: changed ? "Your submitted answer is saved. Your further changes are still a draft." : "Answer saved." };
    }
    case "cancel":
      return state.pending ? state : createAnswerDraft(event.saved);
  }
}
