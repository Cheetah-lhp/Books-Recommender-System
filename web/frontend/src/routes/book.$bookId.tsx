import { useMutation, useQuery, useQueryClient, useSuspenseQuery } from "@tanstack/react-query";
import { Link, createFileRoute, useNavigate } from "@tanstack/react-router";
import {
  Building2,
  Calendar,
  ChevronRight,
  FileText,
  Globe,
  Minus,
  Plus,
  ShoppingBag,
  Sparkles,
  Star,
  Truck,
  X,
  Zap,
} from "lucide-react";
import { Fragment, Suspense, useEffect, useState } from "react";
import { toast } from "sonner";

import { AuthorLinks } from "@/components/readora/AuthorLinks";
import { AppShell } from "@/components/readora/AppShell";
import { BookCover } from "@/components/readora/BookCard";
import { BookCarousel, type BookCarouselFilterPill } from "@/components/readora/BookCarousel";
import { Rating, Stars } from "@/components/readora/Rating";
import { ShelfButton } from "@/components/readora/ShelfButton";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { computeDeterministicBasePrice } from "@/features/books/api";
import type { Book } from "@/features/books/types";
import { useAuth } from "@/lib/auth";
import { authFetch } from "@/lib/auth-api";
import {
  amazonRecsQuery,
  bookQuery,
  preferencesQuery,
  prefetchPdpQueriesDepth2,
  reviewsQuery,
  sampleReviewsQuery,
  similarBooksQuery,
  userBooksQuery,
  warmRelatedBookDetails,
} from "@/lib/data";
import {
  addToCart,
  formatPrice,
} from "@/lib/ecommerce";
import { useI18n } from "@/lib/i18n";
import { normalizeShelfStatus, setShelf, type ShelfStatus } from "@/lib/library";
import {
  useAmazonRecs,
  useRecommendationProfile,
  useRecordBookView,
  useWhyThisBook,
} from "@/lib/recommend";
import { cn } from "@/lib/utils";

/** Run after first paint / idle so page-1 covers beat background PDP warm traffic. */
function scheduleIdleWork(run: () => void, timeoutMs = 1200): () => void {
  if (typeof window !== "undefined" && typeof window.requestIdleCallback === "function") {
    const id = window.requestIdleCallback(() => run(), { timeout: timeoutMs });
    return () => window.cancelIdleCallback(id);
  }
  const timer = setTimeout(run, timeoutMs);
  return () => clearTimeout(timer);
}

export const Route = createFileRoute("/book/$bookId")({
  loader: async ({ context, params }) => {
    const { bookId } = params;
    const { queryClient } = context;
    // Start deferred strips without blocking the hero stream.
    void queryClient.prefetchQuery(amazonRecsQuery(bookId, "similar", 24));
    void queryClient.prefetchQuery(similarBooksQuery(bookId));
    await queryClient.ensureQueryData(bookQuery(bookId));
  },
  head: () => ({
    meta: [
      { title: "Book details — READORA" },
      { name: "description", content: "Read the description, ratings and reviews for this book." },
      { property: "og:title", content: "Book details — READORA" },
      { property: "og:description", content: "Ratings, reviews and recommendations on READORA." },
    ],
  }),
  component: BookPage,
});

function PdpHeroSkeleton() {
  return (
    <div className="space-y-4">
      <div className="h-5 w-48 animate-pulse rounded bg-secondary" />
      <div className="grid gap-6 lg:grid-cols-[220px_minmax(0,1fr)_330px]">
        <div className="aspect-[2/3] w-full animate-pulse rounded-2xl bg-secondary" />
        <div className="surface-card h-80 animate-pulse p-6" />
        <div className="surface-card h-80 animate-pulse p-6" />
      </div>
    </div>
  );
}

function PdpRecsSkeleton() {
  return (
    <div className="below-fold mt-8 space-y-6">
      <div className="h-40 animate-pulse rounded-2xl bg-secondary" />
      <div className="h-52 animate-pulse rounded-2xl bg-secondary" />
      <div className="h-52 animate-pulse rounded-2xl bg-secondary" />
    </div>
  );
}

function BookPage() {
  const { bookId } = Route.useParams();

  return (
    <AppShell>
      <Suspense fallback={<PdpHeroSkeleton />}>
        <BookDetailBody bookId={bookId} />
      </Suspense>
    </AppShell>
  );
}

function PdpRecommendationRails({
  bookId,
  book,
  preferredTags,
}: {
  bookId: string;
  book: Book;
  preferredTags: string[];
}) {
  const { t } = useI18n();
  const qc = useQueryClient();
  const [alsoBoughtFilter, setAlsoBoughtFilter] = useState("");

  const { data: amazonSimilar } = useSuspenseQuery(amazonRecsQuery(bookId, "", 24));
  const { data: alsoLikeDefault = [] } = useSuspenseQuery(similarBooksQuery(bookId));
  const { data: alsoLikePersonalized } = useQuery({
    ...similarBooksQuery(bookId, preferredTags),
    enabled: preferredTags.length > 0,
  });
  const alsoLike = alsoLikePersonalized ?? alsoLikeDefault;

  const { data: amazonFiltered, isLoading: amazonFilterLoading } = useAmazonRecs(
    bookId,
    alsoBoughtFilter,
    24,
  );
  const amazonRecs = alsoBoughtFilter === "" ? amazonSimilar : amazonFiltered;
  const amazonRecsLoading = alsoBoughtFilter !== "" && amazonFilterLoading;

  useEffect(() => {
    setAlsoBoughtFilter("");
  }, [bookId]);

  useEffect(() => {
    if (!amazonRecs) return;
    return scheduleIdleWork(() => {
      warmRelatedBookDetails(
        qc,
        [
          ...(amazonRecs.customers_also_bought?.books ?? []),
          ...(amazonRecs.related_products ?? []),
        ],
        { limit: 8, excludeId: bookId },
      );
    });
  }, [amazonRecs, bookId, qc]);

  useEffect(() => {
    if (!alsoLike.length) return;
    return scheduleIdleWork(() => {
      warmRelatedBookDetails(qc, alsoLike, { limit: 8, excludeId: bookId });
    });
  }, [alsoLike, bookId, qc]);

  const alsoBoughtBooks = amazonRecs?.customers_also_bought?.books ?? [];
  const amazonRelated = amazonRecs?.related_products ?? [];
  const relatedProducts = amazonRelated.length > 0 ? amazonRelated : alsoLike;
  const alsoBoughtLoading = amazonRecsLoading && alsoBoughtBooks.length === 0;
  const relatedLoading =
    relatedProducts.length === 0 && amazonRecsLoading && alsoLike.length === 0;

  const alsoBoughtPills: BookCarouselFilterPill[] =
    amazonRecs?.customers_also_bought?.available_filters &&
    amazonRecs.customers_also_bought.available_filters.length > 0
      ? amazonRecs.customers_also_bought.available_filters
      : [
          ...(book.series_name ? [{ key: "series", label: t("pdp.filterSeries") }] : []),
          ...(book.author_name
            ? [
                {
                  key: "author",
                  label: t("pdp.filterByAuthor").replace("{author}", book.author_name),
                },
              ]
            : []),
          { key: "categories", label: t("categories.title") },
        ];

  return (
    <div className="below-fold mt-8 space-y-6">
      {(alsoBoughtLoading || alsoBoughtBooks.length > 0) && (
        <BookCarousel
          title={t("pdp.alsoBought")}
          books={alsoBoughtBooks}
          isLoading={alsoBoughtLoading}
          filterPills={alsoBoughtPills}
          activeFilter={alsoBoughtFilter || amazonRecs?.customers_also_bought?.filter || ""}
          onFilterChange={setAlsoBoughtFilter}
          priorityCount={5}
          enablePrefetch={false}
        />
      )}

      {(relatedLoading || relatedProducts.length > 0) && (
        <BookCarousel
          title={t("pdp.relatedProducts")}
          books={relatedProducts}
          isLoading={relatedLoading}
          priorityCount={5}
          enablePrefetch={false}
        />
      )}
    </div>
  );
}

function BookDetailBody({ bookId }: { bookId: string }) {
  const { t } = useI18n();
  const { user } = useAuth();
  const navigate = useNavigate();
  const qc = useQueryClient();

  useRecordBookView(bookId);

  const { data } = useSuspenseQuery(bookQuery(bookId));
  const book = data.book;
  const categories = data.categories ?? [];

  const { data: reviews = [] } = useQuery(reviewsQuery(bookId));
  const { data: sampleReviews = [] } = useQuery(sampleReviewsQuery(bookId));
  const { data: preferences } = useQuery(preferencesQuery(user?.id ?? null));
  const { data: recommendationProfile } = useRecommendationProfile(user?.id ?? null);
  const preferredTags = Array.from(
    new Set([...(preferences?.favorite_genres ?? []), ...(recommendationProfile?.genres ?? [])]),
  );
  const { data: shelf = [] } = useQuery(userBooksQuery(user?.id ?? null));
  const { data: why } = useWhyThisBook(user?.id ?? null, bookId);

  const [qty, setQty] = useState(1);
  const [expandedDesc, setExpandedDesc] = useState(false);
  const [selectedStarFilter, setSelectedStarFilter] = useState<number | null>(null);
  const [rating, setRating] = useState(5);
  const [body, setBody] = useState("");

  useEffect(() => {
    setQty(1);
    setExpandedDesc(false);
    setSelectedStarFilter(null);
  }, [bookId]);

  // Defer next-hop warming so page-1 covers and strip paint win the network first.
  useEffect(() => {
    return scheduleIdleWork(() => {
      prefetchPdpQueriesDepth2(qc, bookId);
    });
  }, [bookId, qc]);

  const addToCartMutation = useMutation({
    mutationFn: async () => {
      await addToCart(user?.id ?? null, bookId, qty);
    },
    onSuccess: () => {
      toast.success(t("cart.added") || "Added to cart!");
      void qc.invalidateQueries({ queryKey: ["cart"] });
    },
    onError: () => toast.error("Could not add to cart"),
  });

  const buyNowMutation = useMutation({
    mutationFn: async () => {
      await addToCart(user?.id ?? null, bookId, qty);
    },
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["cart"] });
      void navigate({ to: "/checkout" });
    },
    onError: () => toast.error("Could not proceed to checkout"),
  });

  const shelve = useMutation({
    mutationFn: async (status: ShelfStatus) => {
      if (!user) throw new Error("auth");
      await setShelf(bookId, status);
    },
    onSuccess: () => {
      toast.success("Saved to your library");
      void qc.invalidateQueries({ queryKey: ["user-books"] });
    },
    onError: () => toast.error(user ? "Could not save" : t("auth.signedOut")),
  });

  const review = useMutation({
    mutationFn: async () => {
      if (!user) throw new Error("auth");
      const res = await authFetch("/api/reviews", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ book_id: bookId, rating, body }),
      });
      if (!res.ok) throw new Error("Could not publish");
    },
    onSuccess: () => {
      setBody("");
      toast.success("Review published");
      void qc.invalidateQueries({ queryKey: ["reviews", bookId] });
      void qc.invalidateQueries({ queryKey: ["book", bookId] });
    },
    onError: () => toast.error(user ? "Could not publish" : t("auth.signedOut")),
  });

  if (!book) {
    return (
      <div className="surface-card p-8 text-center">
        <h1 className="font-display text-xl font-bold text-foreground">Book not found</h1>
        <p className="mt-2 text-sm text-muted-foreground">This book is no longer available.</p>
        <Link to="/discover" className="mt-4 inline-block text-sm font-semibold text-gold">
          Browse books
        </Link>
      </div>
    );
  }

  const shelfStatus = normalizeShelfStatus(shelf.find((s) => s.book_id === book.id)?.status);

  const activePrice = computeDeterministicBasePrice(book.id, book.price);
  const activeListPrice =
    book.list_price != null && book.list_price > activePrice
      ? Number(book.list_price.toFixed(2))
      : Number((activePrice * 1.25).toFixed(2));
  const isInStock = true;

  const totalReviews = reviews.length;
  const fallbackPct: Record<number, number> = { 5: 79, 4: 16, 3: 4, 2: 1, 1: 0 };
  const breakdown = [5, 4, 3, 2, 1].map((star) => {
    const count = reviews.filter((r) => Math.round(r.rating) === star).length;
    const pct = totalReviews ? Math.round((count / totalReviews) * 100) : (fallbackPct[star] ?? 0);
    const estCount = totalReviews ? count : Math.round((pct / 100) * book.ratings_count);
    return { star, pct, count: estCount };
  });

  const filteredReviews =
    selectedStarFilter == null
      ? reviews
      : reviews.filter((r) => Math.round(r.rating) === selectedStarFilter);
  const filteredSampleReviews =
    selectedStarFilter == null
      ? sampleReviews
      : sampleReviews.filter((r) => Math.round(r.rating) === selectedStarFilter);

  const hasLongDesc = Boolean(book.description && book.description.length > 260);

  return (
    <>
      {/* Hierarchical Breadcrumb: Books > Category 1 > Category 2 */}
      <nav
        aria-label="Breadcrumb"
        className="mb-5 flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground sm:text-sm"
      >
        <Link to="/discover" className="font-medium transition-colors hover:text-gold">
          {t("pdp.booksBreadcrumb")}
        </Link>
        {categories.slice(0, 2).map((cat) => (
          <Fragment key={cat.slug}>
            <ChevronRight className="h-3.5 w-3.5 shrink-0 rtl:rotate-180" />
            <Link
              to="/category/$slug"
              params={{ slug: cat.slug }}
              className="font-medium transition-colors hover:text-gold"
            >
              {cat.name}
            </Link>
          </Fragment>
        ))}
        <ChevronRight className="h-3.5 w-3.5 shrink-0 rtl:rotate-180" />
        <span className="max-w-[260px] truncate font-semibold text-foreground">{book.title}</span>
      </nav>

      {/* 3-Column PDP Layout */}
      <div className="grid items-start gap-6 lg:grid-cols-[220px_minmax(0,1fr)_330px]">
        {/* Left Column: Cover */}
        <div className="space-y-4">
          <div className="surface-card p-3">
            <BookCover book={book} priority className="mx-auto aspect-[2/3] w-48 lg:w-full" />
          </div>
        </div>

        {/* Center Column: Title, Series, Author, Rating, Description, Spec Icon Bar */}
        <div className="surface-card min-w-0 p-5 sm:p-6">
          <div className="flex flex-wrap items-center gap-2">
            {book.series_name ? (
              <span className="inline-flex items-center rounded-full border border-gold/40 bg-gold/10 px-2.5 py-0.5 text-xs font-semibold text-gold">
                {book.series_name}
              </span>
            ) : null}
            {book.trending_rank != null && book.trending_rank <= 20 ? (
              <span className="inline-flex items-center rounded-full bg-gold px-2.5 py-0.5 text-xs font-bold text-gold-foreground">
                {t("badge.bestSeller")}
              </span>
            ) : null}
          </div>

          <h1 dir="auto" className="mt-2 font-display text-2xl font-extrabold leading-tight text-foreground sm:text-3xl">
            {book.title}
          </h1>

          {(book.authors?.length ? book.authors : book.author_name ? [book.author_name] : []).length > 0 ? (
            <p className="mt-1 text-sm text-muted-foreground">
              by{" "}
              <AuthorLinks
                authors={book.authors?.length ? book.authors : [book.author_name!]}
                linkClassName="font-semibold text-gold hover:underline"
              />
            </p>
          ) : null}

          <div className="mt-3 flex flex-wrap items-center gap-2.5">
            <Rating value={book.rating} />
            <Stars value={book.rating} />
            <a
              href="#reviews"
              className="text-xs text-muted-foreground transition-colors hover:text-gold hover:underline"
            >
              ({book.ratings_count.toLocaleString()} {t("book.ratingsCount")})
            </a>
          </div>

          {categories.length > 0 ? (
            <div className="mt-4 flex flex-wrap gap-2">
              {categories.map((c) => (
                <Link
                  key={c.slug}
                  to="/category/$slug"
                  params={{ slug: c.slug }}
                  className="rounded-full border border-border bg-secondary/70 px-3 py-1 text-xs font-medium text-secondary-foreground transition-colors hover:border-gold hover:text-gold"
                >
                  {c.name}
                </Link>
              ))}
            </div>
          ) : null}

          {/* Expandable description */}
          <div className="mt-5 border-t border-border pt-4">
            <h2 className="mb-2 font-display text-base font-bold text-foreground">
              {t("book.about")}
            </h2>
            <p
              dir="auto"
              className={cn(
                "whitespace-pre-line text-sm leading-relaxed text-muted-foreground",
                !expandedDesc && "line-clamp-5",
              )}
            >
              {book.description || t("sample.noExcerpt")}
            </p>
            {hasLongDesc ? (
              <button
                type="button"
                onClick={() => setExpandedDesc((prev) => !prev)}
                className="mt-2 cursor-pointer text-xs font-semibold text-gold hover:underline"
              >
                {expandedDesc ? t("pdp.readLess") : t("pdp.readMore")}
              </button>
            ) : null}
          </div>

          {why ? (
            <p className="mt-4 flex items-start gap-2 rounded-xl border border-gold/40 bg-gold/10 px-3.5 py-2.5 text-sm text-foreground">
              <Sparkles className="mt-0.5 h-4 w-4 shrink-0 text-gold" />
              <span>{why}</span>
            </p>
          ) : null}

          {/* Spec Icon Bar */}
          <div className="mt-6 grid grid-cols-2 gap-3 border-t border-border pt-5 sm:grid-cols-4">
            <div className="rounded-xl border border-border bg-background/60 p-3 text-center">
              <FileText className="mx-auto h-4 w-4 text-gold" />
              <p className="mt-1.5 text-[11px] text-muted-foreground">{t("pdp.printLength")}</p>
              <p className="mt-0.5 text-xs font-bold text-foreground">
                {book.pages != null ? `${book.pages} pp.` : "—"}
              </p>
            </div>
            <div className="rounded-xl border border-border bg-background/60 p-3 text-center">
              <Globe className="mx-auto h-4 w-4 text-gold" />
              <p className="mt-1.5 text-[11px] text-muted-foreground">{t("book.language")}</p>
              <p className="mt-0.5 text-xs font-bold uppercase text-foreground">
                {book.language || "en"}
              </p>
            </div>
            <div className="rounded-xl border border-border bg-background/60 p-3 text-center">
              <Building2 className="mx-auto h-4 w-4 text-gold" />
              <p className="mt-1.5 text-[11px] text-muted-foreground">{t("pdp.publisher")}</p>
              <p className="mt-0.5 truncate text-xs font-bold text-foreground" title={book.publisher ?? undefined}>
                {book.publisher ?? "—"}
              </p>
            </div>
            <div className="rounded-xl border border-border bg-background/60 p-3 text-center">
              <Calendar className="mx-auto h-4 w-4 text-gold" />
              <p className="mt-1.5 text-[11px] text-muted-foreground">{t("pdp.publicationYear")}</p>
              <p className="mt-0.5 text-xs font-bold text-foreground">
                {/* The catalog holds junk years (e.g. 65535); show them as unknown. */}
                {book.published_year != null && book.published_year <= new Date().getFullYear() + 1
                  ? book.published_year
                  : "—"}
              </p>
            </div>
          </div>
        </div>

        {/* Right Column: Sticky Buy Box */}
        <aside className="surface-card p-5 lg:sticky lg:top-24">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <div className="flex items-baseline gap-2" dir="ltr">
              <span className="text-3xl font-extrabold text-gold tabular-nums">
                {formatPrice(activePrice)}
              </span>
              {activeListPrice > activePrice ? (
                <span className="text-sm text-muted-foreground line-through tabular-nums">
                  {formatPrice(activeListPrice)}
                </span>
              ) : null}
            </div>
            <span
              className={cn(
                "rounded-full px-2.5 py-0.5 text-xs font-bold",
                isInStock
                  ? "bg-emerald-500/15 text-emerald-500"
                  : "bg-destructive/15 text-destructive",
              )}
            >
              {isInStock ? t("badge.inStock") : "Out of Stock"}
            </span>
          </div>

          <div className="mt-2.5 flex items-center gap-2 text-xs text-muted-foreground">
            <Truck className="h-4 w-4 shrink-0 text-gold" />
            <span>{t("badge.freeShipping")}</span>
          </div>

          {/* Quantity Stepper */}
          <div className="mt-4 flex items-center justify-between border-t border-border pt-4">
            <span className="text-xs font-semibold text-muted-foreground">{t("pdp.quantity")}</span>
            <div className="flex items-center rounded-full border border-border bg-background p-1">
              <button
                type="button"
                onClick={() => setQty(Math.max(1, qty - 1))}
                className="flex h-7 w-7 cursor-pointer items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                aria-label="Decrease quantity"
              >
                <Minus className="h-3.5 w-3.5" />
              </button>
              <span className="w-8 text-center text-xs font-bold text-foreground tabular-nums">
                {qty}
              </span>
              <button
                type="button"
                onClick={() => setQty(qty + 1)}
                className="flex h-7 w-7 cursor-pointer items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                aria-label="Increase quantity"
              >
                <Plus className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>

          {/* Cart & Buy Now */}
          <div className="mt-4 space-y-2.5">
            <Button
              onClick={() => addToCartMutation.mutate()}
              disabled={addToCartMutation.isPending || !isInStock}
              className="flex w-full items-center justify-center gap-2 rounded-full bg-gold py-5 text-sm font-bold text-gold-foreground shadow-md shadow-gold/20 hover:bg-gold/90"
            >
              <ShoppingBag className="h-4 w-4" />
              <span>{t("action.addToCart")}</span>
            </Button>

            <Button
              onClick={() => buyNowMutation.mutate()}
              disabled={buyNowMutation.isPending || !isInStock}
              className="flex w-full items-center justify-center gap-2 rounded-full bg-primary py-5 text-sm font-bold text-primary-foreground hover:bg-primary/90"
            >
              <Zap className="h-4 w-4 text-gold" />
              <span>{t("action.buyNow")}</span>
            </Button>
          </div>

          {/* ShelfButton */}
          <div className="mt-4 flex flex-col gap-2 border-t border-border pt-4">
            <ShelfButton
              status={shelfStatus}
              disabled={shelve.isPending}
              className="w-full"
              onChange={(status) => {
                if (!user) {
                  toast.error(t("auth.signedOut"));
                  void navigate({ to: "/login", search: { next: `/book/${bookId}` } });
                  return;
                }
                shelve.mutate(status);
              }}
            />
          </div>
        </aside>
      </div>

      <Suspense fallback={<PdpRecsSkeleton />}>
        <PdpRecommendationRails bookId={bookId} book={book} preferredTags={preferredTags} />
      </Suspense>

      {/* Reviews Section with clickable 5->1 star filter */}
      <section id="reviews" className="below-fold surface-card mt-8 p-5 sm:p-6">
        <h2 className="mb-4 font-display text-xl font-bold text-foreground sm:text-2xl">
          {t("book.ratings")}
        </h2>

        <div className="flex flex-col items-start gap-6 sm:flex-row">
          <div className="mx-auto text-center sm:mx-0">
            <p className="font-display text-4xl font-extrabold text-foreground">
              {book.rating.toFixed(1)}
            </p>
            <Stars value={book.rating} />
            <p className="mt-1 text-xs text-muted-foreground">
              {book.ratings_count.toLocaleString()} {t("book.ratingsCount")}
            </p>
          </div>

          <div className="min-w-0 flex-1 space-y-1.5 self-stretch">
            {breakdown.map((b) => {
              const isSelected = selectedStarFilter === b.star;
              return (
                <button
                  key={b.star}
                  type="button"
                  aria-pressed={isSelected}
                  onClick={() =>
                    setSelectedStarFilter((prev) => (prev === b.star ? null : b.star))
                  }
                  className={cn(
                    "flex w-full cursor-pointer items-center gap-2 rounded-lg px-2 py-1 text-xs transition-colors",
                    isSelected
                      ? "bg-gold/15 font-semibold text-gold ring-1 ring-gold/40"
                      : "text-muted-foreground hover:bg-secondary/70 hover:text-foreground",
                  )}
                >
                  <span className="w-12 text-start">
                    {t("pdp.filterByStar").replace("{star}", String(b.star))}
                  </span>
                  <span className="h-2 flex-1 overflow-hidden rounded-full bg-secondary">
                    <span className="block h-full rounded-full bg-gold" style={{ width: `${b.pct}%` }} />
                  </span>
                  <span className="w-8 text-end tabular-nums">{b.pct}%</span>
                  <span className="w-14 text-end tabular-nums">{b.count.toLocaleString()}</span>
                </button>
              );
            })}
          </div>
        </div>

        {selectedStarFilter != null ? (
          <div className="mt-4 flex flex-wrap items-center gap-2">
            <span className="text-xs font-medium text-gold">
              {t("pdp.filteredByStar").replace("{star}", String(selectedStarFilter))}
            </span>
            <button
              type="button"
              onClick={() => setSelectedStarFilter(null)}
              className="inline-flex cursor-pointer items-center gap-1 rounded-full border border-border bg-secondary px-2.5 py-0.5 text-xs font-medium text-foreground hover:border-gold hover:text-gold"
            >
              <X className="h-3 w-3" />
              {t("pdp.clearStarFilter")}
            </button>
          </div>
        ) : null}

        <div className="mt-5 border-t border-border pt-4">
          <div className="mb-2 flex items-center gap-1">
            {[1, 2, 3, 4, 5].map((r) => (
              <button
                key={r}
                type="button"
                aria-label={`${r} stars`}
                onClick={() => setRating(r)}
                className="cursor-pointer p-0.5"
              >
                <Star className={cn("h-5 w-5", r <= rating ? "fill-gold text-gold" : "text-border")} />
              </button>
            ))}
            <span className="ms-2 text-xs text-muted-foreground">{rating}/5</span>
          </div>
          <Textarea
            dir="auto"
            value={body}
            onChange={(e) => setBody(e.target.value)}
            placeholder={t("book.writeReview")}
            className="min-h-20"
          />
          <Button
            className="mt-2 rounded-full bg-gold text-gold-foreground hover:bg-gold/90"
            disabled={review.isPending}
            onClick={() => review.mutate()}
          >
            {t("book.writeReview")}
          </Button>
        </div>

        <div className="mt-4 space-y-3">
          {filteredReviews.map((r) => (
            <div key={r.id} className="rounded-xl bg-secondary/60 p-3">
              <div className="flex flex-wrap items-center gap-2">
                <p className="text-sm font-semibold text-foreground">{r.profiles?.full_name ?? "Reader"}</p>
                <Stars value={r.rating} size={12} />
                <span className="text-[11px] text-muted-foreground">
                  {new Date(r.created_at).toLocaleDateString()}
                </span>
              </div>
              {r.body ? <p dir="auto" className="mt-1 text-sm text-muted-foreground">{r.body}</p> : null}
            </div>
          ))}
        </div>

        {filteredSampleReviews.length ? (
          <div className="mt-6 border-t border-border pt-4">
            <h3 className="mb-3 text-sm font-semibold text-foreground">Reader reviews from the sample</h3>
            <div className="space-y-3">
              {filteredSampleReviews.map((r) => (
                <article key={r.review_id} className="rounded-xl bg-secondary/60 p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <p className="text-sm font-semibold text-foreground">Reader #{r.user_id}</p>
                    <Stars value={r.rating} size={12} />
                    {r.date_added ? (
                      <span className="text-[11px] text-muted-foreground">
                        {new Date(r.date_added).toLocaleDateString()}
                      </span>
                    ) : null}
                  </div>
                  {r.review_text ? (
                    <p dir="auto" className="mt-1 whitespace-pre-line text-sm text-muted-foreground">{r.review_text}</p>
                  ) : null}
                </article>
              ))}
            </div>
          </div>
        ) : null}
      </section>
    </>
  );
}
