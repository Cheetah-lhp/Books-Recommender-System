import { useQuery } from "@tanstack/react-query";
import { createFileRoute } from "@tanstack/react-router";

import { AppShell } from "@/components/readora/AppShell";
import { BookCard, SectionHeader } from "@/components/readora/BookCard";
import { searchQuery } from "@/lib/data";
import { useI18n } from "@/lib/i18n";

export const Route = createFileRoute("/search")({
  validateSearch: (search: Record<string, unknown>) => ({ q: typeof search["q"] === "string" ? (search["q"] as string) : "" }),
  head: () => ({
    meta: [
      { title: "Search — READORA" },
      { name: "description", content: "Search books by title, author, genre — or describe the book you want in your own words." },
      { property: "og:title", content: "Search — READORA" },
      { property: "og:description", content: "Search books by title, author or describe what you feel like reading." },
    ],
  }),
  component: SearchPage,
});

function SearchPage() {
  const { q } = Route.useSearch();
  const { t } = useI18n();
  const { data: books = [], isFetching } = useQuery(searchQuery(q));

  return (
    <AppShell>
      <SectionHeader title={t("search.results")} subtitle={q} />
      {isFetching ? <p className="text-sm text-muted-foreground">…</p> : null}
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-5">
        {books.map((b) => (
          <BookCard key={b.id} book={b} />
        ))}
      </div>
      {!isFetching && books.length === 0 ? (
        <p className="text-sm text-muted-foreground">{t("profile.empty")}</p>
      ) : null}
    </AppShell>
  );
}
