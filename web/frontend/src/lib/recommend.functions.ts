import { createServerFn } from "@tanstack/react-start";
import { getRequestHeader } from "@tanstack/react-start/server";
import { z } from "zod";

import { requireLocalAuth } from "@/lib/local-auth-middleware";

const API_BASE =
  process.env["API_BASE"] || process.env["VITE_API_URL"] || "http://127.0.0.1:8000";

function authHeaders(): HeadersInit {
  const auth = getRequestHeader("authorization");
  return auth ? { Authorization: auth, "content-type": "application/json" } : { "content-type": "application/json" };
}

export const getForYou = createServerFn({ method: "POST" })
  .middleware([requireLocalAuth])
  .handler(async () => {
    const res = await fetch(`${API_BASE}/api/recommendations/sections`, {
      headers: authHeaders(),
      // Backend serves stale cache instantly; only a true cold miss
      // needs the full model path (its own timeout is 3s).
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
