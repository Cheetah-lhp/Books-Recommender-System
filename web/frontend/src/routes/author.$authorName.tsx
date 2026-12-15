import { useQuery } from "@tanstack/react-query";
import { createFileRoute, useNavigate, useRouterState } from "@tanstack/react-router";
import { UserCheck } from "lucide-react";
import { useEffect, useState } from "react";

import { AuthorLinks } from "@/components/readora/AuthorLinks";
import { AppShell } from "@/components/readora/AppShell";
import { BookCard, BookCover } from "@/components/readora/BookCard";
import { Rating } from "@/components/readora/Rating";
import { splitAuthorNames } from "@/features/books/authors";
import { authorBooksSortedQuery } from "@/features/books/queries";
import type { BookSortOption } from "@/features/books/types";
import { useI18n } from "@/lib/i18n";

export const Route = createFileRoute("/author/$authorName")({
  head: ({ params }) => {
    const name = decodeURIComponent(params.authorName);
    return {
      meta: [
        { title: `Books by ${name} — READORA` },
        { name: "description", content: `Browse books by ${name} in the READORA catalog.` },
        { property: "og:title", content: `Books by ${name} — READORA` },
        { property: "og:description", content: `Browse books by ${name} on READORA.` },
      ],
    };
  },
  component: AuthorPage,
});

function AuthorPage() {
  const { authorName: raw } = Route.useParams();
  const authorName = decodeURIComponent(raw);
  const { t } = useI18n();

  const navigate = useNavigate();
  const coAuthorsFromState = useRouterState({
    select: (s) => {
      const st = s.location.state as { coAuthors?: unknown } | undefined;
      if (!st || !Array.isArray(st.coAuthors)) return null;
      return st.coAuthors.map((n) => String(n)).filter((n) => n.trim().length > 0);
    },
  });

  const parts = splitAuthorNames(authorName);

  useEffect(() => {
    if (parts.length <= 1) return;
    // HistoryState is not module-augmented; coAuthors is read via useRouterState cast.
    void navigate({
      to: "/author/$authorName",
      params: { authorName: parts[0]! },
      state: { coAuthors: parts } as never,
      replace: true,
    });
  }, [authorName]); // intentionally key off raw param; parts derived from it

  const displayName = parts.length > 1 ? parts[0]! : authorName;

  const [sort, setSort] = useState<BookSortOption>("rating");

  const { data: books = [], isLoading } = useQuery(
    authorBooksSortedQuery(displayName, sort, "all"),
  );

  const avgRating =
    books.length > 0
      ? books.reduce((sum, b) => sum + (b.rating || 0), 0) / books.length
      : 0;
  const topBook = books[0];

  const chipAuthors =
    coAuthorsFromState && coAuthorsFromState.length > 1
      ? coAuthorsFromState
      : parts.length > 1
        ? parts
        : null;

  const sortOptions: { value: BookSortOption; label: string }[] = [
    { value: "rating", label: t("author.sortRating") },
    { value: "bestsellers", label: t("author.sortBestsellers") },
    { value: "new_releases", label: t("author.sortNew") },
    { value: "title", label: t("author.sortTitle") },
  ];

  return (
    <AppShell>
      {/* Author Info Card */}
      <section className="surface-card mb-6 flex flex-col items-start justify-between gap-5 p-5 sm:flex-row sm:items-center sm:p-6">
        <div className="flex items-center gap-4">
          {topBook ? (
            <BookCover book={topBook} className="h-24 w-16 shrink-0 rounded-xl" />
          ) : (
            <div className="flex h-24 w-16 shrink-0 items-center justify-center rounded-xl border border-border bg-secondary text-gold">
              <UserCheck className="h-7 w-7" />
            </div>
          )}
          <div className="min-w-0">
            <p className="text-xs font-semibold uppercase tracking-wider text-gold">
              Author
            </p>
            <h1 className="mt-0.5 font-display text-2xl font-extrabold text-foreground sm:text-3xl">
              {displayName}
            </h1>
            <div className="mt-1.5 flex flex-wrap items-center gap-3 text-sm text-muted-foreground">
              <span>
                {isLoading
                  ? t("author.loading")
                  : t("author.sub").replace("{count}", String(books.length))}
              </span>
              {books.length > 0 ? <Rating value={avgRating} className="text-sm" /> : null}
            </div>
            {chipAuthors ? (
              <div className="mt-2 text-sm text-muted-foreground">
                <AuthorLinks
                  authors={chipAuthors}
                  linkClassName="font-medium text-gold hover:underline"
                />
              </div>
            ) : null}
          </div>
        </div>
      </section>

      {/* Sort Controls */}
      <div className="mb-6 flex flex-wrap items-center justify-end gap-3">
        <label className="flex items-center gap-2 text-xs font-medium text-muted-foreground sm:text-sm">
          <span>{t("author.sortLabel")}:</span>
          <select
            value={sort}
            onChange={(e) => setSort(e.target.value as BookSortOption)}
            className="h-9 rounded-lg border border-border bg-card px-3 text-sm font-medium text-foreground focus:border-gold focus:outline-none"
          >
            {sortOptions.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </label>
      </div>

      {/* Books Grid */}
      <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-5">
        {books.map((b) => (
          <BookCard key={b.id} book={b} />
        ))}
      </div>
      {!isLoading && books.length === 0 ? (
        <p className="mt-4 text-sm text-muted-foreground">{t("author.empty")}</p>
      ) : null}
    </AppShell>
  );
}