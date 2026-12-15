import { memo, useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { BookOpen } from "lucide-react";

import { AuthorLinks } from "@/components/readora/AuthorLinks";
import { Rating } from "@/components/readora/Rating";
import {
  prefetchPdpQueries,
  prefetchPdpQueriesDepth2,
  seedBookDetailCache,
} from "@/features/books/queries";
import type { Book } from "@/features/books/types";
import { formatPrice, getDeterministicBasePrice } from "@/lib/ecommerce";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";

function openLibraryCover(
  isbn13?: string | null,
  isbn?: string | null,
): string | null {
  const clean = (v?: string | null) => (v ?? "").replace(/[^0-9Xx]/g, "");
  const cand = clean(isbn13) || clean(isbn);
  return cand ? `https://covers.openlibrary.org/b/isbn/${cand}-L.jpg` : null;
}

export const BookCover = memo(function BookCover({
  book,
  className,
  priority = false,
}: {
  book: Pick<Book, "title" | "cover_url" | "isbn" | "isbn13">;
  className?: string | undefined;
  /** Above-the-fold / carousel page-1: eager fetch so beige placeholders clear first. */
  priority?: boolean | undefined;
}) {
  // Source chain: catalog cover_url -> Open Library by ISBN -> placeholder.
  // List cards cannot afford a backend resolve per card, so a dead primary
  // (e.g. an Open Library id URL that times out) falls through to the ISBN
  // URL instead of jumping straight to the placeholder. Goodreads "nophoto"
  // placeholder URLs are skipped so they never mask the fallback attempt.
  const sources = useMemo(() => {
    const out: string[] = [];
    const primary = book.cover_url?.trim() ?? "";
    if (primary && !primary.toLowerCase().includes("nophoto")) {
      out.push(primary);
    }
    const fallback = openLibraryCover(book.isbn13, book.isbn);
    if (fallback && !out.includes(fallback)) {
      out.push(fallback);
    }
    return out;
  }, [book.cover_url, book.isbn, book.isbn13]);
  const [sourceIndex, setSourceIndex] = useState(0);
  useEffect(() => setSourceIndex(0), [book.cover_url, book.isbn, book.isbn13]);
  const src = sources[sourceIndex] ?? null;
  return (
    <div
      className={cn(
        "relative overflow-hidden rounded-xl border border-border bg-secondary shadow-card",
        className,
      )}
    >
      {src ? (
        <img
          key={src}
          src={src}
          alt={book.title}
          width={200}
          height={300}
          decoding="async"
          loading={priority ? "eager" : "lazy"}
          fetchPriority={priority ? "high" : "auto"}
          referrerPolicy="no-referrer"
          onError={() => setSourceIndex((prev) => prev + 1)}
          className="h-full w-full object-cover"
        />
      ) : (
        <span className="flex h-full w-full items-center justify-center text-muted-foreground">
          <BookOpen className="h-6 w-6" />
        </span>
      )}
    </div>
  );
});

export const BookCard = memo(function BookCard({
  book,
  className,
  formatBadge,
  showFormat = false,
  showListPrice = true,
  badge,
  priority = false,
  enablePrefetch = true,
}: {
  book: Book;
  className?: string | undefined;
  formatBadge?: string | undefined;
  showFormat?: boolean | undefined;
  showListPrice?: boolean | undefined;
  badge?: "bestseller" | "deal" | string | null | undefined;
  /** Eager cover fetch for carousel page-1 / above-the-fold. */
  priority?: boolean | undefined;
  /** When false (e.g. PDP related strips), skip IO/hover API prefetch so covers win the network. */
  enablePrefetch?: boolean | undefined;
}) {
  const { t } = useI18n();
  const qc = useQueryClient();
  const rootRef = useRef<HTMLDivElement | null>(null);
  const prefetchedRef = useRef(false);
  const hoverIntentTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const bookId = String(book.id);

  const clearHoverIntent = () => {
    if (hoverIntentTimerRef.current == null) return;
    clearTimeout(hoverIntentTimerRef.current);
    hoverIntentTimerRef.current = null;
  };

  const prefetchDepth2 = () => {
    if (!enablePrefetch) return;
    clearHoverIntent();
    seedBookDetailCache(qc, book);
    prefetchedRef.current = true;
    prefetchPdpQueriesDepth2(qc, bookId);
  };

  const onHoverIntentEnter = () => {
    if (!enablePrefetch) return;
    clearHoverIntent();
    hoverIntentTimerRef.current = setTimeout(prefetchDepth2, 140);
  };

  const onNavigateIntent = () => {
    // Seed before route change so PDP does not flash the full-page skeleton.
    seedBookDetailCache(qc, book);
    if (!enablePrefetch) return;
    prefetchedRef.current = true;
    prefetchPdpQueries(qc, bookId);
  };

  useEffect(() => {
    prefetchedRef.current = false;
    clearHoverIntent();
    if (!enablePrefetch) return;
    const el = rootRef.current;
    if (!el || typeof IntersectionObserver === "undefined") return;

    const observer = new IntersectionObserver(
      (entries) => {
        if (!entries.some((entry) => entry.isIntersecting)) return;
        if (prefetchedRef.current) return;
        prefetchedRef.current = true;
        seedBookDetailCache(qc, book);
        prefetchPdpQueries(qc, bookId);
        observer.disconnect();
      },
      { rootMargin: "200px 0px", threshold: 0.01 },
    );
    observer.observe(el);
    return () => {
      clearHoverIntent();
      observer.disconnect();
    };
  }, [book, bookId, qc, enablePrefetch]);

  const price = getDeterministicBasePrice(book);
  const listPrice =
    book.list_price != null && book.list_price > price
      ? Number(book.list_price.toFixed(2))
      : Number((price * 1.25).toFixed(2));

  const normalizeFormatLabel = (rawFormat: string | null | undefined): string | undefined => {
    const f = (rawFormat ?? "").trim().toLowerCase();
    if (!f) return undefined;
    if (f.includes("ebook") || f.includes("kindle")) return t("format.ebook");
    if (f.includes("hardcover")) return t("format.hardcover");
    if (f.includes("audio")) return t("format.audiobook");
    if (f.includes("paper")) return t("format.paperback");
    return rawFormat ?? undefined;
  };

  const resolvedFormatLabel = showFormat
    ? formatBadge ??
      (book.is_ebook
        ? t("format.ebook")
        : normalizeFormatLabel(book.format) ?? book.formats?.[0]?.label)
    : undefined;

  const badgeTextRaw = badge ?? book.deal_badge;
  const isBestSeller =
    badge === "bestseller" ||
    Boolean(badgeTextRaw && badgeTextRaw.toLowerCase().includes("best")) ||
    (badge == null && !book.deal_badge && book.trending_rank != null && book.trending_rank <= 20);
  const isDeal =
    !isBestSeller && (badge === "deal" || Boolean(badgeTextRaw && badgeTextRaw.trim().length > 0));

  const resolvedBadgeLabel = isBestSeller
    ? badge && badge !== "bestseller"
      ? badge
      : t("book.bestSeller")
    : isDeal
      ? badgeTextRaw && badgeTextRaw !== "deal"
        ? badgeTextRaw
        : t("book.deal")
      : null;

  return (
    <div
      ref={rootRef}
      className={cn("group block", className)}
      onPointerEnter={onHoverIntentEnter}
      onPointerLeave={clearHoverIntent}
      onFocus={prefetchDepth2}
      onTouchStart={prefetchDepth2}
      onPointerDown={onNavigateIntent}
    >
      <Link to="/book/$bookId" params={{ bookId }} className="block">
        <div className="relative">
          <BookCover
            book={book}
            priority={priority}
            className="aspect-[2/3] w-full transition-transform group-hover:-translate-y-1"
          />
          {resolvedBadgeLabel ? (
            <span
              className={cn(
                "absolute top-2 start-2 rounded-md px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide shadow-sm",
                isBestSeller
                  ? "bg-gold text-gold-foreground"
                  : "bg-emerald-600 text-white",
              )}
            >
              {resolvedBadgeLabel}
            </span>
          ) : null}
        </div>
        <p dir="auto" className="mt-3 line-clamp-2 min-h-[2.5rem] text-sm font-bold leading-snug text-foreground group-hover:text-gold transition-colors">
          {book.title}
        </p>
      </Link>

      {book.authors?.length || book.author_name ? (
        <AuthorLinks
          authors={book.authors?.length ? book.authors : [book.author_name!]}
          className="mt-0.5 block truncate text-xs text-muted-foreground"
          linkClassName="transition-colors hover:text-gold hover:underline"
        />
      ) : null}

      <Link to="/book/$bookId" params={{ bookId }} className="mt-1 flex items-center gap-1.5 text-xs">
        <Rating value={book.rating} className="text-xs" />
        {book.ratings_count > 0 ? (
          <span className="text-muted-foreground tabular-nums">
            ({book.ratings_count.toLocaleString()})
          </span>
        ) : null}
      </Link>

      {resolvedFormatLabel ? (
        <div className="mt-1.5">
          <span className="inline-block rounded-md border border-border bg-secondary/70 px-1.5 py-0.5 text-[10px] font-medium text-secondary-foreground">
            {resolvedFormatLabel}
          </span>
        </div>
      ) : null}

      <div className="mt-1.5 flex flex-wrap items-baseline gap-1.5" dir="ltr">
        <span className="text-sm font-bold text-gold tabular-nums">{formatPrice(price)}</span>
        {showListPrice && listPrice > price ? (
          <span className="text-xs text-muted-foreground line-through tabular-nums">
            {formatPrice(listPrice)}
          </span>
        ) : null}
      </div>
    </div>
  );
});

export function SectionHeader({
  title,
  subtitle,
  action,
}: {
  title: string;
  subtitle?: string | undefined;
  action?: React.ReactNode | undefined;
}) {
  return (
    <div className="mb-4 grid grid-cols-[minmax(0,1fr)_auto] items-center gap-3">
      <div className="min-w-0">
        <h2 className="truncate font-display text-xl font-bold text-foreground sm:text-2xl">{title}</h2>
        {subtitle ? <p className="truncate text-sm text-muted-foreground">{subtitle}</p> : null}
      </div>
      {action}
    </div>
  );
}
