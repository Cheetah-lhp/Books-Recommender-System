import { useEffect, useRef } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useServerFn } from "@tanstack/react-start";
import { toast } from "sonner";

import { normalizeBook } from "@/features/books/api";
import { amazonRecsQuery, popularAuthorsQuery } from "@/features/books/queries";
import type {
  Book,
    BrowsingHistoryResponse,
  FollowedAuthor,
} from "@/features/books/types";
import { authFetch } from "@/lib/auth-api";
import { EMPTY_PROFILE, type RecommendationProfile } from "@/lib/preferences";
import { getForYou } from "@/lib/recommend.functions";

export type RecommendedBook = Book & { why: string };
export type RecommendationSection = { key: string; title: string; books: RecommendedBook[] };

/** Single source of truth for the For You query key (languages included). */
export function forYouQueryKey(userId: string | null, languages: string[] = []) {
  return ["for-you", userId, languages] as const;
}

const SESSION_ID_STORAGE_KEY = "brs_session_id";

export function getOrCreateSessionId(): string {
  if (typeof window === "undefined") return "";
  try {
    const existing = window.localStorage.getItem(SESSION_ID_STORAGE_KEY);
    if (existing && existing.trim().length > 0) return existing;
    const generated =
      typeof window.crypto?.randomUUID === "function"
        ? window.crypto.randomUUID()
        : `sess-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
    window.localStorage.setItem(SESSION_ID_STORAGE_KEY, generated);
    return generated;
  } catch {
    return "";
  }
}

export function recordMediumEvent(bookId: string | number | undefined): void {
  if (typeof window === "undefined") return;
  const normalizedId = bookId != null ? String(bookId).trim() : "";
  if (!normalizedId) return;
  const sessionId = getOrCreateSessionId();
  const headers: Record<string, string> = { "content-type": "application/json" };
  if (sessionId) headers["X-Session-ID"] = sessionId;
  void authFetch("/api/recommendations/events/medium", {
    method: "POST",
    headers,
    body: JSON.stringify({ book_id: normalizedId }),
    signal: AbortSignal.timeout(3000),
  }).catch(() => {
    /* non-blocking telemetry */
  });
}

export function useRecordBookView(bookId: string | undefined) {
  const qc = useQueryClient();
  const recordedRef = useRef<string | null>(null);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const normalizedId = bookId != null ? String(bookId).trim() : "";
    if (!normalizedId || recordedRef.current === normalizedId) return;
    recordedRef.current = normalizedId;

    const sessionId = getOrCreateSessionId();
    const headers: Record<string, string> = { "content-type": "application/json" };
    if (sessionId) headers["X-Session-ID"] = sessionId;

    void authFetch("/api/recommendations/events/weak", {
      method: "POST",
      headers,
      body: JSON.stringify({ book_id: normalizedId }),
    })
      .then((res) => {
        if (res.ok) {
          void qc.invalidateQueries({ queryKey: ["browsing-history"] });
          // Deliberately no ["session-recs"] invalidation: refetching
          // after every view re-runs the session model per page view.
          // The query's staleTime + backend SWR cover freshness instead.
        }
      })
      .catch(() => {
        /* non-blocking telemetry */
      });
  }, [bookId, qc]);
}

export function useBrowsingHistory(limit = 12) {
  const safeLimit = Math.min(50, Math.max(1, limit));
  return useQuery({
    queryKey: ["browsing-history", safeLimit],
    enabled: typeof window !== "undefined",
    queryFn: async (): Promise<BrowsingHistoryResponse> => {
      try {
        const sessionId = getOrCreateSessionId();
        const headers: Record<string, string> = {};
        if (sessionId) headers["X-Session-ID"] = sessionId;
        const url = `/api/recommendations/browsing-history?limit=${safeLimit}`;
        let res = await authFetch(url, { headers });
        // authFetch drops a session it cannot refresh; retry once as a guest.
        if (res.status === 401) res = await authFetch(url, { headers });
        if (!res.ok) {
          return { keep_browsing: [], inspired_by_history: [] };
        }
        const raw = (await res.json()) as Record<string, unknown>;
        const keep = Array.isArray(raw["keep_browsing"])
          ? raw["keep_browsing"]
              .filter((b): b is Record<string, unknown> => Boolean(b && typeof b === "object"))
              .map(normalizeBook)
          : [];
        const inspired = Array.isArray(raw["inspired_by_history"])
          ? raw["inspired_by_history"]
              .filter((b): b is Record<string, unknown> => Boolean(b && typeof b === "object"))
              .map(normalizeBook)
          : [];
        return { keep_browsing: keep, inspired_by_history: inspired };
      } catch {
        return { keep_browsing: [], inspired_by_history: [] };
      }
    },
    staleTime: 60 * 1000,
    refetchOnWindowFocus: false,
  });
}

export type SessionRecommendations = {
  books: RecommendedBook[];
  mode: string;
  degraded: boolean;
};

const EMPTY_SESSION_RECS: SessionRecommendations = { books: [], mode: "empty", degraded: false };

/**
 * "You might like": session hybrid model over the ordered events the backend logged.
 * Returns an empty list (never throws) when the session is empty or the model is unavailable.
 */
export function useSessionRecommendations(limit = 20) {
  const safeLimit = Math.min(50, Math.max(1, limit));
  return useQuery({
    queryKey: ["session-recs", safeLimit],
    enabled: typeof window !== "undefined",
    queryFn: async (): Promise<SessionRecommendations> => {
      try {
        const sessionId = getOrCreateSessionId();
        const headers: Record<string, string> = { "content-type": "application/json" };
        if (sessionId) headers["X-Session-ID"] = sessionId;
        const request = () =>
          authFetch("/api/recommendations/session", {
            method: "POST",
            headers,
            body: JSON.stringify({ limit: safeLimit }),
            signal: AbortSignal.timeout(6000),
          });
        let res = await request();
        if (res.status === 401) res = await request();
        if (!res.ok) return EMPTY_SESSION_RECS;
        const raw = (await res.json()) as {
          books?: unknown;
          meta?: { mode?: string; degraded?: boolean };
        };
        const books = Array.isArray(raw.books)
          ? raw.books
              .filter((b): b is Record<string, unknown> => Boolean(b && typeof b === "object"))
              .map((b) => ({
                ...normalizeBook(b),
                why: typeof b["why"] === "string" ? (b["why"] as string) : "",
              }))
          : [];
        return {
          books,
          mode: raw.meta?.mode ?? "hybrid",
          degraded: Boolean(raw.meta?.degraded),
        };
      } catch {
        return EMPTY_SESSION_RECS;
      }
    },
    staleTime: 60 * 1000,
    refetchOnWindowFocus: false,
  });
}

export function useAmazonRecs(
  bookId: string,
  alsoBoughtFilter = "",
  limit = 24,
) {
  return useQuery(amazonRecsQuery(bookId, alsoBoughtFilter, limit));
}

export function usePopularAuthors(limit = 12) {
  return useQuery(popularAuthorsQuery(limit));
}

export function useFollowedAuthors(userId: string | null) {
  return useQuery({
    queryKey: ["followed-authors", userId],
    enabled: Boolean(userId),
    queryFn: async (): Promise<FollowedAuthor[]> => {
      try {
        const res = await authFetch("/api/users/me/followed-authors");
        if (!res.ok) return [];
        const rows = (await res.json()) as Record<string, unknown>[];
        if (!Array.isArray(rows)) return [];
        return rows.map((r) => ({
          id: Number(r["id"] ?? 0),
          author_name: String(r["author_name"] ?? ""),
          created_at: String(r["created_at"] ?? ""),
        }));
      } catch {
        return [];
      }
    },
    staleTime: 2 * 60 * 1000,
  });
}

export function useFollowAuthor(userId: string | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (authorName: string): Promise<FollowedAuthor> => {
      if (!userId) throw new Error("Sign in to follow authors.");
      const res = await authFetch("/api/users/me/followed-authors", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ author_name: authorName }),
      });
      if (!res.ok) throw new Error("Could not follow author");
      const raw = (await res.json()) as Record<string, unknown>;
      return {
        id: Number(raw["id"] ?? 0),
        author_name: String(raw["author_name"] ?? authorName),
        created_at: String(raw["created_at"] ?? new Date().toISOString()),
      };
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["followed-authors", userId] });
    },
  });
}

export function useUnfollowAuthor(userId: string | null) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (authorName: string): Promise<void> => {
      if (!userId) throw new Error("Sign in to follow authors.");
      const res = await authFetch(
        `/api/users/me/followed-authors/${encodeURIComponent(authorName)}`,
        { method: "DELETE" },
      );
      if (!res.ok) throw new Error("Could not unfollow author");
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["followed-authors", userId] });
    },
  });
}

export function useRecommendationProfile(userId: string | null) {
  return useQuery({
    queryKey: ["recommendation-profile", userId],
    enabled: Boolean(userId),
    queryFn: async (): Promise<RecommendationProfile | null> => {
      const res = await authFetch("/api/users/me/recommendation-profile");
      if (!res.ok) return null;
      const data = await res.json();
      return { ...EMPTY_PROFILE, ...data, user_id: userId! } as RecommendationProfile;
    },
  });
}

export function useSaveRecommendationProfile(userId: string | null) {
  const qc = useQueryClient();
  const fetchForYou = useServerFn(getForYou);
  return useMutation({
    mutationFn: async (patch: Partial<Omit<RecommendationProfile, "user_id">>) => {
      if (!userId) throw new Error("You need an account to save preferences.");
      const res = await authFetch("/api/users/me/recommendation-profile", {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          genres: patch.genres ?? [],
          themes: patch.themes ?? [],
          reading_mood: patch.reading_mood ?? null,
          reading_frequency: patch.reading_frequency ?? null,
          preferred_book_length: patch.preferred_book_length ?? null,
          favorite_books: patch.favorite_books ?? [],
          preferred_languages: patch.preferred_languages ?? [],
          reading_goal_yearly: patch.reading_goal_yearly ?? null,
        }),
      });
      if (!res.ok) throw new Error("Could not save preferences");
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["recommendation-profile", userId] });
      // Related products follow the saved reading languages.
      void qc.invalidateQueries({ queryKey: ["books", "amazon-recs"] });
      void qc.invalidateQueries({ queryKey: ["browsing-history"] });
      void qc.invalidateQueries({ queryKey: ["session-recs"] });
      // Warm the next For You fetch instead of forcing a refetch storm.
      if (userId) {
        void qc.prefetchQuery({
          queryKey: forYouQueryKey(userId),
          queryFn: () => fetchForYou({ data: undefined }),
          staleTime: 60 * 1000,
        });
      }
    },
  });
}

export function useForYou(userId: string | null, temporaryLanguages: string[] = []) {
  const fetchForYou = useServerFn(getForYou);
  const browserLanguage =
    typeof navigator !== "undefined"
      ? navigator.languages?.join(",") || navigator.language || undefined
      : undefined;
  return useQuery({
    queryKey: forYouQueryKey(userId, temporaryLanguages),
    enabled: Boolean(userId),
    queryFn: async (): Promise<{ sections: RecommendationSection[]; hasProfile: boolean }> => {
      return (await fetchForYou({
        data: {
          languages: temporaryLanguages.length ? temporaryLanguages : undefined,
          browserLanguage,
        },
      })) as {
        sections: RecommendationSection[];
        hasProfile: boolean;
      };
    },
    staleTime: 60 * 1000,
    refetchOnWindowFocus: false,
  });
}

export function useWhyThisBook(userId: string | null, bookId: string) {
  const qc = useQueryClient();
  return useQuery({
    queryKey: ["why-book", userId, bookId],
    enabled: Boolean(userId && bookId),
    queryFn: async (): Promise<string | null> => {
      // Read from the already-fetched For You sections instead of a
      // second server round-trip that recomputes the full ranking.
      // Prefix match: the active query may carry a language filter.
      const matches = qc.getQueriesData<{
        sections: RecommendationSection[];
      }>({ queryKey: ["for-you", userId] });
      for (const [, forYou] of matches) {
        if (!forYou) continue;
        for (const section of forYou.sections ?? []) {
          for (const book of section.books ?? []) {
            if (String(book.id) === bookId) return book.why ?? null;
          }
        }
      }
      return null;
    },
  });
}

export function useRecommendationFeedback(userId: string | null) {
  const qc = useQueryClient();
  const fetchForYou = useServerFn(getForYou);
  return useMutation({
    mutationFn: async (input: { bookId: string; feedback: "good" | "not_for_me"; reason?: string }) => {
      if (!userId) throw new Error("Sign in to send feedback.");
      const res = await authFetch("/api/users/me/recommendation-feedback", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ book_id: input.bookId, feedback: input.feedback }),
      });
      if (!res.ok) throw new Error("Could not save feedback");
    },
    onSuccess: () => {
      toast.success("Thanks — your recommendations will improve.");
      if (userId) {
        void qc.prefetchQuery({
          queryKey: forYouQueryKey(userId),
          queryFn: () => fetchForYou({ data: undefined }),
          staleTime: 60 * 1000,
        });
      }
    },
    onError: (e: Error) => toast.error(e.message),
  });
}

export function useNotInterested(userId: string | null) {
  const qc = useQueryClient();
  const fetchForYou = useServerFn(getForYou);
  return useMutation({
    mutationFn: async (bookId: string) => {
      if (!userId) throw new Error("Sign in to hide books.");
      const res = await authFetch("/api/users/me/recommendation-feedback", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ book_id: bookId, feedback: "not_for_me" }),
      });
      if (!res.ok) throw new Error("Could not hide book");
    },
    onSuccess: () => {
      toast.success("Hidden from your recommendations.");
      if (userId) {
        void qc.prefetchQuery({
          queryKey: forYouQueryKey(userId),
          queryFn: () => fetchForYou({ data: undefined }),
          staleTime: 60 * 1000,
        });
      }
    },
    onError: (e: Error) => toast.error(e.message),
  });
}
