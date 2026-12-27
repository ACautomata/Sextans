import { useState } from "react";
import type { Artifact, ArtifactAction } from "@sextans/api-client";
import { artifactFieldMessage, fallbackErrorMessage } from "../domain";

export type ArtifactDecideHandler = (
  action: ArtifactAction,
  payload?: Record<string, unknown>,
) => void | Promise<boolean>;

export type ArtifactDecisionHandler = (
  artifact: Artifact,
  action: ArtifactAction,
  payload?: Record<string, unknown>,
) => void | Promise<boolean>;

export const SAVE_FAILED_MESSAGE = "保存失败，修改已保留，请重试";

export interface ArtifactEditState {
  editing: boolean;
  saving: boolean;
  editError: string | null;
  beginEditing: (prepare: () => void) => void;
  cancelEditing: () => void;
  submitEdit: (
    validate: () => string | null,
    buildPayload: () => Record<string, unknown>,
  ) => Promise<void>;
}

export function useArtifactEdit(onDecide?: ArtifactDecideHandler): ArtifactEditState {
  const [editing, setEditing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [editError, setEditError] = useState<string | null>(null);

  function beginEditing(prepare: () => void) {
    setEditError(null);
    prepare();
    setEditing(true);
  }

  function cancelEditing() {
    setEditError(null);
    setEditing(false);
  }

  async function submitEdit(
    validate: () => string | null,
    buildPayload: () => Record<string, unknown>,
  ) {
    const problem = validate();
    if (problem) {
      setEditError(problem);
      return;
    }
    setEditError(null);
    setSaving(true);
    try {
      const result = await onDecide?.("edit", buildPayload());
      if (result === false) {
        setEditError(SAVE_FAILED_MESSAGE);
        return;
      }
      setEditing(false);
    } catch (error) {
      const field = artifactFieldMessage(error);
      setEditError(field ? `保存失败，修改已保留（${field}）` : fallbackErrorMessage(error, SAVE_FAILED_MESSAGE));
    } finally {
      setSaving(false);
    }
  }

  return { editing, saving, editError, beginEditing, cancelEditing, submitEdit };
}
