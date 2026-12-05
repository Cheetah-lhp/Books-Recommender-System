import { createServerFn } from "@tanstack/react-start";
import { getRequestHeader } from "@tanstack/react-start/server";
import { z } from "zod";

import { requireLocalAuth } from "@/lib/local-auth-middleware";

const API_BASE =
  process.env["API_BASE"] || process.env["VITE_API_URL"] || "http://127.0.0.1:8000";

function authHeaders(browserLanguage?: string): HeadersInit {
  const auth = getRequestHeader("authorization");
  const acceptLang = browserLanguage || getRequestHeader("accept-language");
  const headers: Record<string, string> = { "content-type": "application/json" };
  if (auth) headers["Authorization"] = auth;
  if (acceptLang) headers["Accept-Language"] = acceptLang;
  return headers;
}

const ForYouInput = z
  .object({
    languages: z.array(z.string()).optional(),
    browserLanguage: z.string().optional(),
  })
  .optional();

export const getForYou = createServerFn({ method: "POST" })
  .middleware([requireLocalAuth])
  .inputValidator((data: unknown) => ForYouInput.parse(data))
  .handler(async ({ data }) => {
    const params = new URLSearchParams();
    for (const lang of data?.languages ?? []) {
      if (lang.trim()) params.append("language", lang.trim());
    }
    const qs = params.toString();
    const res = await fetch(`${API_BASE}/api/recommendations/sections${qs ? `?${qs}` : ""}`, {
      headers: authHeaders(data?.browserLanguage),
      // Backend serves stale cache instantly; cold misses are bounded by
      // its 3s model timeout, so 6s fails fast instead of hanging.
      signal: AbortSignal.timeout(6_000),
    });
    if (!res.ok) return { sections: [], hasProfile: false };
    const json = (await res.json()) as {
      sections?: { key: string; title: string; books: Array<Record<string, unknown> & { why?: string }> }[];
    };
    const sections = (json.sections ?? []).map((s) => ({
      key: s.key,
      title: s.title,
      books: (s.books ?? []).map((b) => {
        const book = (b as { book?: Record<string, unknown> }).book ?? b;
        return { ...book, why: (b as { why?: string }).why ?? "" };
      }),
    }));
    const hasProfile = sections.some((s) => s.key === "genre" || s.books.length > 0);
    return { sections, hasProfile };
  });

// NOTE: no getWhyThisBook server function — useWhyThisBook reads the
// already-fetched For You sections from the query cache instead of
// recomputing the full ranking for a single "why" string.

const SearchInput = z.object({ query: z.string().min(2).max(300) });

export const naturalSearch = createServerFn({ method: "POST" })
  .inputValidator((data: unknown) => SearchInput.parse(data))
  .handler(async ({ data }) => {
    const res = await fetch(
      `${API_BASE}/api/books/search?q=${encodeURIComponent(data.query)}&limit=12`,
      { signal: AbortSignal.timeout(10_000) },
    );
    if (!res.ok) return { interpreted: null, books: [] as never[] };
    const books = (await res.json()) as Record<string, unknown>[];
    return {
      interpreted: { genres: [] as string[], themes: [] as string[], length: null, similarTo: null },
      books: books.map((b) => ({ ...b, why: "Matched your search." })),
    };
  });

export const getMlStatus = createServerFn({ method: "GET" }).handler(async () => {
  return { models: { recommender: "hybrid-serving", sentiment: "off", query: "off" } };
});
