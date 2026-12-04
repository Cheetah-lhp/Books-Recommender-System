import { useQuery } from "@tanstack/react-query";
import { Link, createFileRoute } from "@tanstack/react-router";
import { BookOpen, Sparkles, UserCheck } from "lucide-react";

import { AppShell } from "@/components/readora/AppShell";
import { BookCover, SectionHeader } from "@/components/readora/BookCard";
import { BookCarousel } from "@/components/readora/BookCarousel";
import { NextInSession } from "@/components/readora/NextInSession";
import { Rating } from "@/components/readora/Rating";
import { Button } from "@/components/ui/button";
import { bestsellersQuery, newReleasesQuery } from "@/features/books/queries";
import { useAuth } from "@/lib/auth";
import { READORA_CATEGORY_DEFS } from "@/lib/categories";
import { useI18n } from "@/lib/i18n";
import {
  useBrowsingHistory,
  usePopularAuthors,
  useRecommendationProfile,
} from "@/lib/recommend";

export const Route = createFileRoute("/")({
  head: () => ({
    meta: [
      { title: "READORA — Your Next Great Book" },
      {
        name: "description",
        content:
          "Personalized book recommendations based on your interests, mood and reading history. Discover top-rated books and browse by genre.",
      },
      { property: "og:title", content: "READORA — Your Next Great Book" },
      {
        property: "og:description",
        content: "Personalized book recommendations and a curated catalog of great reads.",
      },
    ],
  }),
  component: Index,
});

function Index() {
  const { t } = useI18n();
  const { user } = useAuth();

  const { data: profile } = useRecommendationProfile(user?.id ?? null);
  const { data: browsingHistory } = useBrowsingHistory(12);
  const { data: newReleases = [], isLoading: newReleasesLoading } = useQuery(
    newReleasesQuery(15, "all"),
  );
  const { data: bestsellers = [], isLoading: bestsellersLoading } = useQuery(
    bestsellersQuery(15, "all"),
  );
  const { data: popularAuthors = [], isLoading: authorsLoading } = usePopularAuthors(10);

  const hasGenres = Boolean(profile?.genres?.length);
  const keepBrowsing = browsingHistory?.keep_browsing ?? [];
  const inspiredByHistory = browsingHistory?.inspired_by_history ?? [];

  return (
    <AppShell>
      <section className="relative overflow-hidden rounded-3xl border border-border bg-card px-5 py-5 shadow-card sm:px-10 sm:py-6">
        <div className="pointer-events-none absolute inset-y-0 end-0 w-1/2 hero-glow" />
        <div className="relative grid items-center gap-6 md:grid-cols-[55%_45%]">
          <div className="min-w-0">
            <h1 className="font-display text-3xl font-extrabold leading-tight text-foreground sm:text-5xl">
              {t("hero.title1")}
              <br />
              {t("hero.title2")}
              <br />
              <span className="text-gold">{t("hero.title3")}</span>
            </h1>
            <p className="mt-3 max-w-md text-sm text-muted-foreground sm:text-base">{t("hero.sub")}</p>
            <div className="mt-5 flex flex-wrap gap-3">
              <Button asChild className="rounded-full bg-primary px-6 text-primary-foreground hover:bg-primary/90">
                <Link to="/discover">
                  {t("hero.cta1")}
                </Link>
              </Button>
              <Button
                asChild
                variant="outline"
                className="rounded-full border-border px-6 text-foreground hover:bg-accent"
              >
                {!user ? (
                  <Link to="/login" search={{ next: "/recommend" }}>
                    {t("hero.cta2")}
                  </Link>
                ) : hasGenres ? (
                  <Link to="/discover">
                    {t("hero.cta2")}
                  </Link>
                ) : (
                  <Link to="/recommend">{t("hero.cta2")}</Link>
                )}
              </Button>
            </div>
          </div>
          <div className="relative flex min-w-0 items-center justify-center md:justify-end">
            <img
              src="/chatbot_avatar.png"
              alt="READORA owl mascot reading a glowing book"
              width={1024}
              height={1024}
              className="h-auto w-full max-w-[380px] object-contain sm:max-w-[460px] md:w-[520px] md:max-w-none lg:w-[560px] xl:w-[600px]"
            />
          </div>
        </div>
      </section>

      {/* Session hybrid (Co-visitation + SASRec); hidden until the session has >= 1 event */}
      <NextInSession className="mt-6" />

      {/* Keep Browsing & Inspired by browsing history (auto-shown when >= 1 viewed book) */}
      {keepBrowsing.length > 0 ? (
        <div className="mt-6">
          <BookCarousel title={t("store.keepBrowsing")} books={keepBrowsing} />
        </div>
      ) : null}

      {inspiredByHistory.length > 0 ? (
        <div className="mt-8">
          <BookCarousel title={t("store.inspiredByHistory")} books={inspiredByHistory} />
        </div>
      ) : null}

      {/* What everyone's reading — New releases */}
      <div className="mt-8">
        <BookCarousel
          title={t("store.newReleases")}
          books={newReleases}
          isLoading={newReleasesLoading}
          seeMoreTo="/discover"
        />
      </div>

      {/* Best sellers */}
      <div className="mt-8">
        <BookCarousel
          title={t("store.bestSellers")}
          books={bestsellers}
          isLoading={bestsellersLoading}
          seeMoreTo="/top-rated"
        />
      </div>

      {/* Popular authors & series */}
      <section className="mt-10">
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
      <section className="mt-10">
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

      {/* AI Recommender banner in READORA dark/gold theme */}
      <section className="mt-10 overflow-hidden rounded-3xl border border-gold/40 bg-card p-6 shadow-card sm:p-8">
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
    </AppShell>
  );
}
