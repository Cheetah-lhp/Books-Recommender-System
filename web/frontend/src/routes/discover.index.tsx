import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { Link, createFileRoute } from "@tanstack/react-router";
import { BookOpen, Sparkles, UserCheck } from "lucide-react";
import { useRef, useState } from "react";

import { AppShell } from "@/components/readora/AppShell";
import { BookCard, BookCover, SectionHeader } from "@/components/readora/BookCard";
import { BookCarousel } from "@/components/readora/BookCarousel";
import { NextInSession } from "@/components/readora/NextInSession";
import { Rating } from "@/components/readora/Rating";
import { Button } from "@/components/ui/button";
import {
  availableLanguagesQuery,
  bestsellersQuery,
  booksFilteredPageQuery,
  newReleasesQuery,
} from "@/features/books/queries";
import { myReviewsQuery } from "@/features/reviews/queries";
import { useAuth } from "@/lib/auth";
import { READORA_CATEGORY_DEFS } from "@/lib/categories";
import { useI18n } from "@/lib/i18n";
import { RATING_THRESHOLD } from "@/lib/library";
import {
  useBrowsingHistory,
  useForYou,
  usePopularAuthors,
  useRecommendationProfile,
} from "@/lib/recommend";

export const Route = createFileRoute("/discover/")({
  head: () => ({
    meta: [
      { title: "Discover Books — READORA" },
      { name: "description", content: "Browse the catalog and unlock personalized recommendations on READORA." },
      { property: "og:title", content: "Discover Books — READORA" },
      { property: "og:description", content: "Browse books and get personalized recommendations after you sign in." },
    ],
  }),
  component: DiscoverPage,
});

function DiscoverPage() {
  const { t } = useI18n();
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(48);
  const [tempLanguage, setTempLanguage] = useState<string>("");
  const allBooksRef = useRef<HTMLElement>(null);

  const { user } = useAuth();
  const { data: profile } = useRecommendationProfile(user?.id ?? null);
  const { data: availableLanguages = [] } = useQuery(availableLanguagesQuery());
  const { data: myReviews = [] } = useQuery(myReviewsQuery(user?.id ?? null));
  const ratedCount = myReviews.length;
  const coldStart = Boolean(user) && ratedCount < RATING_THRESHOLD;
  const ready = Boolean(user) && ratedCount >= RATING_THRESHOLD;
  const { data: forYou } = useForYou(
    ready ? user?.id ?? null : null,
    tempLanguage ? [tempLanguage] : [],
  );

  const { data: browsingHistory } = useBrowsingHistory(12);
  const { data: newReleases = [], isLoading: newReleasesLoading } = useQuery(
    newReleasesQuery(15, "all"),
  );
  const { data: bestsellers = [], isLoading: bestsellersLoading } = useQuery(
    bestsellersQuery(15, "all"),
  );
  const { data: popularAuthors = [], isLoading: authorsLoading } = usePopularAuthors(10);

  const {
    data: bookPage,
    isLoading: booksLoading,
    isFetching: booksFetching,
  } = useQuery({
    ...booksFilteredPageQuery({
      page,
      limit: pageSize,
      format: "all",
      sort: "rating",
      language: tempLanguage || undefined,
    }),
    placeholderData: keepPreviousData,
  });
  const all = bookPage?.books ?? [];

  const keepBrowsing = browsingHistory?.keep_browsing ?? [];
  const inspiredByHistory = browsingHistory?.inspired_by_history ?? [];

  const handlePageChange = (newPage: number) => {
    setPage(newPage);
    requestAnimationFrame(() => {
      allBooksRef.current?.scrollIntoView({ behavior: "smooth" });
    });
  };

  return (
    <AppShell>

      {!user ? (
        <section className="mb-8 rounded-2xl border border-border bg-card p-6 shadow-card">
          <h1 className="font-display text-2xl font-bold text-foreground">{t("discover.signInTitle")}</h1>
          <p className="mt-2 max-w-2xl text-sm text-muted-foreground">{t("discover.signInSub")}</p>
          <div className="mt-4 flex flex-wrap gap-3">
            <Button asChild className="rounded-full bg-primary text-primary-foreground">
              <Link to="/login" search={{ next: "/recommend" }}>
                {t("action.login")}
              </Link>
            </Button>
            <Button asChild variant="outline" className="rounded-full">
              <Link to="/signup">{t("action.signup")}</Link>
            </Button>
          </div>
        </section>
      ) : null}

      {user && coldStart ? (
        <section className="mb-8 rounded-2xl border border-emerald-500/30 bg-emerald-500/10 p-6">
          <div className="mb-3 h-2 overflow-hidden rounded-full bg-emerald-500/20">
            <div
              className="h-full rounded-full bg-emerald-600 transition-all"
              style={{ width: `${Math.min(100, (ratedCount / RATING_THRESHOLD) * 100)}%` }}
            />
          </div>
          <h1 className="font-display text-2xl font-bold text-foreground">{t("discover.almostReady")}</h1>
          <p className="mt-2 max-w-2xl text-sm text-muted-foreground">{t("discover.almostReadySub")}</p>
          <ul className="mt-4 list-disc space-y-2 ps-5 text-sm text-foreground">
            <li>
              <Link
                to="/recommend"
                search={{ step: "rate" }}
                className="font-semibold text-gold underline-offset-2 hover:underline"
              >
                {t("discover.rateMore")}
              </Link>{" "}
              ({ratedCount}/{RATING_THRESHOLD})
            </li>
            <li>
              <Link
                to="/recommend"
                search={{ step: "genres" }}
                className="font-semibold text-gold underline-offset-2 hover:underline"
              >
                {t("discover.refineGenres")}
              </Link>
              {profile?.genres?.length ? ` — ${profile.genres.join(", ")}` : ""}
            </li>
            <li>{t("discover.addShelves")}</li>
          </ul>
        </section>
      ) : null}

      {ready && forYou?.sections?.length ? (
        <div className="mb-10 space-y-8">
          <div className="flex flex-wrap items-end justify-between gap-4">
            <div>
              <h1 className="font-display text-2xl font-extrabold text-foreground sm:text-3xl">
                {t("discover.recsTitle")}
              </h1>
              <p className="mt-1 text-sm text-muted-foreground">
                {t("discover.recsSub")}{" "}
                <Link to="/recommend" className="font-medium text-gold underline-offset-2 hover:underline">
                  {t("discover.improve")}
                </Link>
              </p>
            </div>
            {availableLanguages.length > 1 ? (
              <label className="flex items-center gap-2 text-xs font-medium text-muted-foreground">
                Language (this session)
                <select
                  value={tempLanguage}
                  onChange={(e) => {
                    setTempLanguage(e.target.value);
                    setPage(1);
                  }}
                  className="h-9 rounded-full border border-border bg-background px-3 text-xs font-semibold text-foreground"
                  aria-label="Temporary reading language filter"
                >
                  <option value="">
                    {profile?.preferred_languages?.length
                      ? `Saved (${profile.preferred_languages.join(", ").toUpperCase()})`
                      : "Auto (default)"}
                  </option>
                  {availableLanguages.map((lang) => (
                    <option key={lang.code} value={lang.code}>
                      {lang.label}
                    </option>
                  ))}
                </select>
              </label>
            ) : null}
          </div>
          {forYou.sections.map((section) => (
            <BookCarousel
              key={section.key}
              title={section.title}
              books={section.books}
            />
          ))}
        </div>
      ) : null}

      <NextInSession className="mb-8" />

      {/* Keep Browsing & Inspired by browsing history */}
      {keepBrowsing.length > 0 ? (
        <div className="mb-8">
          <BookCarousel title={t("store.keepBrowsing")} books={keepBrowsing} />
        </div>
      ) : null}

      {inspiredByHistory.length > 0 ? (
        <div className="mb-8">
          <BookCarousel title={t("store.inspiredByHistory")} books={inspiredByHistory} />
        </div>
      ) : null}

      {/* What everyone's reading — New releases */}
      <div className="mb-8">
        <BookCarousel
          title={t("store.newReleases")}
          books={newReleases}
          isLoading={newReleasesLoading}
        />
      </div>

      {/* Best sellers */}
      <div className="mb-8">
        <BookCarousel
          title={t("store.bestSellers")}
          books={bestsellers}
          isLoading={bestsellersLoading}
          seeMoreTo="/top-rated"
        />
      </div>

      {/* Popular authors & series */}
      <section className="mb-10">
        <SectionHeader title={t("store.popularAuthors")} />
        {authorsLoading ? (
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-5">
            {[0, 1, 2, 3, 4].map((slot) => (
              <div key={slot} className="surface-card h-28 animate-pulse p-4" />
            ))}
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-5">
            {popularAuthors.slice(0, 10).map((author) => (
              <Link
                key={author.author_name}
                to="/author/$authorName"
                params={{ authorName: author.author_name }}
                className="surface-card group flex items-center gap-3 p-3.5 transition-colors hover:border-gold/50"
              >
                {author.top_book ? (
                  <BookCover book={author.top_book} className="h-16 w-11 shrink-0 rounded-lg" />
                ) : (
                  <div className="flex h-16 w-11 shrink-0 items-center justify-center rounded-lg border border-border bg-secondary text-gold">
                    <UserCheck className="h-5 w-5" />
                  </div>
                )}
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-bold text-foreground transition-colors group-hover:text-gold">
                    {author.author_name}
                  </p>
                  <p className="mt-0.5 text-xs text-muted-foreground">
                    {t("store.booksCount").replace("{count}", String(author.book_count))}
                  </p>
                  <div className="mt-1 flex items-center gap-2">
                    <Rating value={author.avg_rating} className="text-xs" />
                    {author.top_book?.series_name ? (
                      <span className="truncate rounded-full bg-gold/15 px-2 py-0.5 text-[10px] font-semibold text-gold">
                        {author.top_book.series_name}
                      </span>
                    ) : null}
                  </div>
                </div>
              </Link>
            ))}
          </div>
        )}
      </section>

      {/* Explore top categories */}
      <section className="mb-10">
        <SectionHeader
          title={t("store.exploreCategories")}
          subtitle={t("categories.sub")}
          action={
            <Button asChild variant="outline" size="sm" className="rounded-full">
              <Link to="/discover/categories">{t("action.viewAll")}</Link>
            </Button>
          }
        />
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-5">
          {READORA_CATEGORY_DEFS.map((cat) => (
            <Link
              key={cat.slug}
              to="/category/$slug"
              params={{ slug: cat.slug }}
              className="surface-card group flex items-center gap-2.5 px-4 py-3 text-sm font-semibold text-foreground transition-colors hover:border-gold/60 hover:text-gold"
            >
              <BookOpen className="h-4 w-4 shrink-0 text-gold" />
              <span className="truncate">{cat.name}</span>
            </Link>
          ))}
        </div>
      </section>

      {/* AI Recommender banner */}
      <section className="mb-10 overflow-hidden rounded-3xl border border-gold/40 bg-card p-6 shadow-card sm:p-8">
        <div className="flex flex-col items-start justify-between gap-5 md:flex-row md:items-center">
          <div className="max-w-2xl">
            <div className="inline-flex items-center gap-1.5 rounded-full border border-gold/40 bg-gold/10 px-3 py-1 text-xs font-bold uppercase tracking-wider text-gold">
              <Sparkles className="h-3.5 w-3.5" />
              AI Recommender
            </div>
            <h2 className="mt-3 font-display text-2xl font-extrabold text-foreground sm:text-3xl">
              {t("store.aiBannerTitle")}
            </h2>
            <p className="mt-1.5 text-sm text-muted-foreground sm:text-base">
              {t("store.aiBannerSub")}
            </p>
          </div>
          <Button
            asChild
            className="shrink-0 rounded-full bg-gold px-6 py-5 text-sm font-bold text-gold-foreground hover:bg-gold/90"
          >
            <Link to="/recommend">
              <Sparkles className="me-1.5 h-4 w-4" />
              {t("store.aiBannerCta")}
            </Link>
          </Button>
        </div>
      </section>

      {/* Full catalog grid */}
      <section ref={allBooksRef} className="mt-10 scroll-mt-20">
        <SectionHeader
          title={t("discover.allBooks")}
          subtitle={bookPage ? `${bookPage.total.toLocaleString()} books in the catalog` : "Browse the full catalog"}
        />
        {booksLoading && !bookPage ? (
          <p className="text-sm text-muted-foreground">Loading books…</p>
        ) : all.length ? (
          <>
            <div
              className={`grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-5 transition-opacity duration-200 ${
                booksFetching ? "opacity-60" : "opacity-100"
              }`}
            >
              {all.map((book) => (
                <BookCard key={book.id} book={book} />
              ))}
            </div>
            <div className="mt-6 flex flex-wrap items-center justify-center gap-3">
              <label className="flex items-center gap-2 text-sm text-muted-foreground">
                Per page
                <select
                  value={pageSize}
                  onChange={(event) => {
                    setPageSize(Number(event.target.value));
                    handlePageChange(1);
                  }}
                  className="h-9 rounded-lg border border-border bg-background px-2 text-foreground"
                  aria-label="Books per page"
                >
                  {[24, 48, 96].map((size) => (
                    <option key={size} value={size}>
                      {size}
                    </option>
                  ))}
                </select>
              </label>
              <Button
                type="button"
                variant="outline"
                disabled={page <= 1 || booksLoading}
                onClick={() => handlePageChange(Math.max(1, page - 1))}
              >
                Previous
              </Button>
              <span className="text-sm text-muted-foreground">
                Page {bookPage?.page ?? page} of {bookPage?.pages ?? 1}
              </span>
              <Button
                type="button"
                variant="outline"
                disabled={page >= (bookPage?.pages ?? 1) || booksLoading}
                onClick={() => handlePageChange(Math.min(bookPage?.pages ?? page, page + 1))}
              >
                Next
              </Button>
            </div>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">No books found.</p>
        )}
      </section>
    </AppShell>
  );
}
