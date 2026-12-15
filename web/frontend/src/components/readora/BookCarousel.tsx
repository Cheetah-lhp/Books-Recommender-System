import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link } from "@tanstack/react-router";
import useEmblaCarousel from "embla-carousel-react";
import { ChevronLeft, ChevronRight } from "lucide-react";

import { BookCard } from "@/components/readora/BookCard";
import { Button } from "@/components/ui/button";
import type { Book } from "@/features/books/types";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type BookCarouselFilterPill = {
  key: string;
  label: string;
};

export type BookCarouselProps = {
  title: string;
  subtitle?: string | undefined;
  books: Book[];
  isLoading?: boolean | undefined;
  emptyText?: string | undefined;
  seeMoreAction?: ReactNode | undefined;
  seeMoreTo?: string | undefined;
  seeMoreLabel?: string | undefined;
  filterPills?: BookCarouselFilterPill[] | undefined;
  activeFilter?: string | undefined;
  onFilterChange?: ((key: string) => void) | undefined;
  className?: string | undefined;
  /** First N covers load eager/high (Embla page 1 ≈ 5 on lg). */
  priorityCount?: number | undefined;
  /** Forwarded to BookCard; false on PDP strips to avoid prefetch starving covers. */
  enablePrefetch?: boolean | undefined;
};

export function BookCarousel({
  title,
  subtitle,
  books,
  isLoading = false,
  emptyText,
  seeMoreAction,
  seeMoreTo,
  seeMoreLabel,
  filterPills,
  activeFilter,
  onFilterChange,
  className,
  priorityCount = 0,
  enablePrefetch = true,
}: BookCarouselProps) {
  const { t, dir } = useI18n();
  const options = useMemo(
    () => ({ align: "start" as const, slidesToScroll: "auto" as const, containScroll: "trimSnaps" as const, direction: dir }),
    [dir],
  );
  const [emblaRef, emblaApi] = useEmblaCarousel(options);

  const [currentPage, setCurrentPage] = useState(1);
  const [totalPages, setTotalPages] = useState(() => Math.max(1, Math.ceil(books.length / 5)));
  const [canPrev, setCanPrev] = useState(false);
  const [canNext, setCanNext] = useState(books.length > 1);

  const syncTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const syncPagination = useCallback(() => {
    if (!emblaApi) return;
    if (syncTimer.current) return; // debounce: coalesce scroll/select bursts
    syncTimer.current = setTimeout(() => {
      syncTimer.current = null;
      if (!emblaApi) return;
      const snaps = emblaApi.scrollSnapList();
      setTotalPages(Math.max(1, snaps.length));
      setCurrentPage(emblaApi.selectedScrollSnap() + 1);
      setCanPrev(emblaApi.canScrollPrev());
      setCanNext(emblaApi.canScrollNext());
    }, 60);
  }, [emblaApi]);

  useEffect(() => {
    if (!emblaApi) return;
    syncPagination();
    emblaApi.on("select", syncPagination);
    emblaApi.on("reInit", syncPagination);
    return () => {
      emblaApi.off("select", syncPagination);
      emblaApi.off("reInit", syncPagination);
    };
  }, [emblaApi, syncPagination]);

  const firstBookId = books[0]?.id ?? "";
  useEffect(() => {
    if (!emblaApi) return;
    emblaApi.reInit({
      align: "start",
      slidesToScroll: "auto",
      containScroll: "trimSnaps",
      direction: dir,
    });
    emblaApi.scrollTo(0, true);
    syncPagination();
  }, [emblaApi, books.length, firstBookId, activeFilter, dir, syncPagination]);

  return (
    <section className={cn("surface-card p-4 sm:p-5", className)}>
      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <h2 className="truncate font-display text-xl font-bold text-foreground sm:text-2xl">
            {title}
          </h2>
          {subtitle ? (
            <p className="mt-0.5 truncate text-sm text-muted-foreground">{subtitle}</p>
          ) : null}
        </div>

        <div className="flex items-center gap-2 sm:gap-3">
          {books.length > 0 && !isLoading ? (
            <span className="text-xs font-medium text-muted-foreground tabular-nums">
              {t("carousel.pageOf")
                .replace("{page}", String(currentPage))
                .replace("{total}", String(totalPages))}
            </span>
          ) : null}

          {seeMoreAction ? (
            seeMoreAction
          ) : seeMoreTo ? (
            <Link
              to={seeMoreTo as never}
              className="text-xs font-semibold text-gold transition-colors hover:underline"
            >
              {seeMoreLabel ?? t("carousel.seeMore")}
            </Link>
          ) : null}

          <div className="flex items-center gap-1.5">
            <Button
              type="button"
              variant="outline"
              size="icon"
              disabled={isLoading || !canPrev}
              onClick={() => emblaApi?.scrollPrev()}
              aria-label={t("carousel.prev")}
              className="h-8 w-8 rounded-full border-border bg-background/80 hover:border-gold hover:text-gold disabled:opacity-40"
            >
              <ChevronLeft className="h-4 w-4 rtl:rotate-180" />
            </Button>
            <Button
              type="button"
              variant="outline"
              size="icon"
              disabled={isLoading || !canNext}
              onClick={() => emblaApi?.scrollNext()}
              aria-label={t("carousel.next")}
              className="h-8 w-8 rounded-full border-border bg-background/80 hover:border-gold hover:text-gold disabled:opacity-40"
            >
              <ChevronRight className="h-4 w-4 rtl:rotate-180" />
            </Button>
          </div>
        </div>
      </div>

      {filterPills && filterPills.length > 0 ? (
        <div className="mb-4 flex flex-wrap gap-2">
          {filterPills.map((pill) => {
            const isActive = activeFilter === pill.key;
            return (
              <button
                key={pill.key}
                type="button"
                onClick={() => onFilterChange?.(pill.key)}
                className={cn(
                  "cursor-pointer rounded-full border px-3 py-1 text-xs font-medium transition-colors",
                  isActive
                    ? "border-gold bg-gold font-semibold text-gold-foreground"
                    : "border-border bg-background text-foreground hover:border-gold hover:text-gold",
                )}
              >
                {pill.label}
              </button>
            );
          })}
        </div>
      ) : null}

      {isLoading ? (
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5">
          {[0, 1, 2, 3, 4].map((slot) => (
            <div key={slot} className="space-y-2">
              <div className="aspect-[2/3] w-full animate-pulse rounded-xl bg-secondary" />
              <div className="h-4 w-4/5 animate-pulse rounded bg-secondary" />
              <div className="h-3 w-1/2 animate-pulse rounded bg-secondary" />
            </div>
          ))}
        </div>
      ) : books.length === 0 ? (
        emptyText ? (
          <p className="py-4 text-sm text-muted-foreground">{emptyText}</p>
        ) : null
      ) : (
        <div ref={emblaRef} className="overflow-hidden">
          <div className="flex gap-4">
            {books.map((book, index) => (
              <div
                key={String(book.id)}
                className="min-w-0 shrink-0 grow-0 basis-[calc((100%-1rem)/2)] sm:basis-[calc((100%-2rem)/3)] md:basis-[calc((100%-3rem)/4)] lg:basis-[calc((100%-4rem)/5)]"
              >
                <BookCard
                  book={book}
                  priority={index < priorityCount}
                  enablePrefetch={enablePrefetch}
                />
              </div>
            ))}
          </div>
        </div>
      )}
    </section>
  );
}
