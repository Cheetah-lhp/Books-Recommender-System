import { memo, useEffect, useState } from "react";
import { Link } from "@tanstack/react-router";
import { BookOpen } from "lucide-react";

import { Rating } from "@/components/readora/Rating";
import type { Book } from "@/features/books/types";
import { formatPrice, getDeterministicBasePrice } from "@/lib/ecommerce";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export const BookCover = memo(function BookCover({
  book,
  className,
}: {
  book: Pick<Book, "title" | "cover_url">;
  className?: string | undefined;
}) {
  const [hasError, setHasError] = useState(false);
  useEffect(() => setHasError(false), [book.cover_url]);
  return (
    <div
      className={cn(
        "relative overflow-hidden rounded-xl border border-border bg-secondary shadow-card",
        className,
      )}
    >
      {book.cover_url && !hasError ? (
        <img
          src={book.cover_url}
          alt={book.title}
          width={200}
          height={300}
          decoding="async"
          loading="lazy"
          referrerPolicy="no-referrer"
          onError={() => setHasError(true)}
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
}: {
  book: Book;
  className?: string | undefined;
  formatBadge?: string | undefined;
  showFormat?: boolean | undefined;
  showListPrice?: boolean | undefined;
  badge?: "bestseller" | "deal" | string | null | undefined;
}) {
  const { t } = useI18n();
  const bookId = String(book.id);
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
    <div className={cn("group block", className)}>
      <Link to="/book/$bookId" params={{ bookId }} className="block">
        <div className="relative">
          <BookCover
            book={book}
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
        <p className="mt-3 line-clamp-2 min-h-[2.5rem] text-sm font-bold leading-snug text-foreground group-hover:text-gold transition-colors">
          {book.title}
        </p>
      </Link>

      {book.author_name ? (
        <Link
          to="/author/$authorName"
          params={{ authorName: book.author_name }}
          className="mt-0.5 block truncate text-xs text-muted-foreground transition-colors hover:text-gold hover:underline"
        >
          {book.author_name}
        </Link>
      ) : (
        <p className="mt-0.5 truncate text-xs text-muted-foreground">{book.author_name}</p>
      )}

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
