import { useEffect, useState } from "react";
import { ApiError } from "@sextans/api-client";
import { apiErrorMessage, artifactFieldMessage, fallbackErrorMessage, limitCode, limitMessage } from "../domain";

type Notice = string | null | { until: number; seconds: number };

export function requestNotice(error: unknown, fallback: string, format = apiErrorMessage): Notice {
  if (error instanceof ApiError && limitCode(error) === "RATE_LIMITED") {
    const seconds = error.retryAfter;
    if (seconds && Number.isFinite(seconds) && seconds > 0) {
      return { until: Date.now() + seconds * 1000, seconds };
    }
  }
  return format(error, fallback);
}

export function fallbackRequestNotice(error: unknown, fallback: string): Notice {
  return requestNotice(error, fallback, fallbackErrorMessage);
}

export function artifactRequestNotice(error: unknown, fallback: string): Notice {
  return requestNotice(error, fallback, (failure, base) => {
    const field = artifactFieldMessage(failure);
    if (field) {
      return `产物校验未通过（${field}）。请编辑产物修正后重试，或拒绝该产物。`;
    }
    return fallbackErrorMessage(failure, base);
  });
}

export function useRequestError() {
  const [notice, setError] = useState<Notice>(null);
  const until = notice && typeof notice === "object" ? notice.until : null;
  useEffect(() => {
    if (until === null) return;
    const timer = window.setInterval(() => {
      // A background tab can miss ticks. Always count from the response deadline.
      const seconds = Math.ceil((until - Date.now()) / 1000);
      setError((current) => {
        if (!current || typeof current === "string" || current.until !== until) return current;
        return seconds > 0 ? { until, seconds } : null;
      });
    }, 1000);
    return () => window.clearInterval(timer);
  }, [until]);
  const message = notice && typeof notice === "object" ? limitMessage("RATE_LIMITED", notice.seconds) : notice;
  return [message, setError] as const;
}
