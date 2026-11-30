import { Fragment, useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { Plus, ShoppingBag } from "lucide-react";
import { toast } from "sonner";

import { BookCover } from "@/components/readora/BookCard";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { getFormatOption } from "@/features/books/api";
import type { Book } from "@/features/books/types";
import { useAuth } from "@/lib/auth";
import {
  addToCart,
  formatPrice,
  getFormatPrice,
} from "@/lib/ecommerce";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type FrequentlyBoughtTogetherProps = {
  currentBook: Book;
  recommendedBooks: Book[];
  selectedFormat?: string | undefined;
  className?: string | undefined;
};

type BundleItem = {
  book: Book;
  format: string;
  formatLabel: string;
  price: number;
  isCurrent: boolean;
};

export function FrequentlyBoughtTogether({
  currentBook,
  recommendedBooks,
  selectedFormat,
  className,
}: FrequentlyBoughtTogetherProps) {
  const { t } = useI18n();
  const { user } = useAuth();
  const qc = useQueryClient();
  const [isAdding, setIsAdding] = useState(false);

  const bundleBooks = useMemo(() => {
    const currentId = String(currentBook.id);
    const seen = new Set<string>([currentId]);
    const extras: Book[] = [];
    for (const candidate of recommendedBooks) {
      const cid = String(candidate.id);
      if (!seen.has(cid)) {
        seen.add(cid);
        extras.push(candidate);
      }
      if (extras.length >= 2) break;
    }
    return [currentBook, ...extras];
  }, [currentBook, recommendedBooks]);

  const bundleKey = bundleBooks.map((b) => String(b.id)).join(",");
  const [selectedIds, setSelectedIds] = useState<string[]>(() =>
    bundleBooks.map((b) => String(b.id)),
  );

  useEffect(() => {
    setSelectedIds(bundleBooks.map((b) => String(b.id)));
  }, [bundleKey]);

  const formatLabelFor = (fmt: string): string => {
    switch (fmt.toLowerCase()) {
      case "hardcover":
        return t("format.hardcover");
      case "ebook":
        return t("format.ebook");
      case "audiobook":
        return t("format.audiobook");
      default:
        return t("format.paperback");
    }
  };

  const bundleItems = useMemo<BundleItem[]>(() => {
    return bundleBooks.map((book, idx) => {
      const isCurrent = idx === 0;
      const rawFmt = isCurrent
        ? selectedFormat ??
          (book.is_ebook ? "ebook" : book.format ?? book.formats?.[0]?.format ?? "paperback")
        : book.is_ebook
          ? "ebook"
          : book.format ?? book.formats?.[0]?.format ?? "paperback";
      const fmt = rawFmt.toLowerCase();
      const opt = getFormatOption(book, fmt);
      const price = getFormatPrice(book, fmt);
      return {
        book,
        format: opt?.format ?? fmt,
        formatLabel: opt?.label ?? formatLabelFor(fmt),
        price,
        isCurrent,
      };
    });
  }, [bundleBooks, selectedFormat, t]);

  if (bundleItems.length < 2) {
    return null;
  }

  const selectedSet = new Set(selectedIds);
  const selectedItems = bundleItems.filter((entry) => selectedSet.has(String(entry.book.id)));
  const totalPrice = selectedItems.reduce((sum, entry) => sum + entry.price, 0);

  const handleToggle = (id: string, checked: boolean) => {
    setSelectedIds((prev) => {
      if (checked) {
        return prev.includes(id) ? prev : [...prev, id];
      }
      return prev.filter((item) => item !== id);
    });
  };

  const handleAddSelected = async () => {
    if (selectedItems.length === 0 || isAdding) return;
    setIsAdding(true);
    try {
      for (const entry of selectedItems) {
        await addToCart(user?.id ?? null, String(entry.book.id), 1, entry.format);
      }
      await qc.invalidateQueries({ queryKey: ["cart"] });
      toast.success(t("fbt.addedCount").replace("{count}", String(selectedItems.length)));
    } catch {
      toast.error("Could not add selected books to cart");
    } finally {
      setIsAdding(false);
    }
  };

  return (
    <section className={cn("surface-card p-5 sm:p-6", className)}>
      <h2 className="font-display text-xl font-bold text-foreground sm:text-2xl">
        {t("fbt.title")}
      </h2>

      <div className="mt-4 flex flex-col gap-5 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex flex-wrap items-center gap-3">
          {bundleItems.map((entry, idx) => {
            const bid = String(entry.book.id);
            const active = selectedSet.has(bid);
            return (
              <Fragment key={bid}>
                {idx > 0 ? (
                  <Plus
                    className="h-4 w-4 shrink-0 text-muted-foreground"
                    aria-hidden="true"
                  />
                ) : null}
                <Link
                  to="/book/$bookId"
                  params={{ bookId: bid }}
                  className={cn(
                    "block transition-opacity",
                    !active && "opacity-45",
                  )}
                >
                  <BookCover
                    book={entry.book}
                    className="h-28 w-20 rounded-lg sm:h-32 sm:w-24"
                  />
                </Link>
              </Fragment>
            );
          })}
        </div>

        <div className="flex flex-col items-start gap-2 rounded-xl border border-border bg-background/60 p-4 lg:min-w-[240px]">
          <div className="flex items-baseline gap-2">
            <span className="text-sm text-muted-foreground">{t("fbt.totalPrice")}:</span>
            <span className="text-xl font-extrabold text-gold tabular-nums" dir="ltr">
              {formatPrice(totalPrice)}
            </span>
          </div>
          <Button
            type="button"
            disabled={selectedItems.length === 0 || isAdding}
            onClick={() => void handleAddSelected()}
            className="w-full rounded-full bg-gold font-bold text-gold-foreground hover:bg-gold/90"
          >
            <ShoppingBag className="h-4 w-4" />
            {selectedItems.length === bundleItems.length
              ? t("fbt.addAll")
              : t("fbt.addSelected")}
          </Button>
        </div>
      </div>

      <ul className="mt-5 space-y-2.5 border-t border-border pt-4">
        {bundleItems.map((entry) => {
          const bid = String(entry.book.id);
          const checkboxId = `fbt-item-${bid}`;
          const isSelected = selectedSet.has(bid);
          return (
            <li key={bid} className="flex items-start gap-3 text-sm">
              <Checkbox
                id={checkboxId}
                checked={isSelected}
                onCheckedChange={(checked) => handleToggle(bid, checked === true)}
                className="mt-0.5 border-gold data-[state=checked]:bg-gold data-[state=checked]:text-gold-foreground"
              />
              <label
                htmlFor={checkboxId}
                className="flex flex-1 cursor-pointer flex-wrap items-baseline justify-between gap-2"
              >
                <span className="text-foreground">
                  {entry.isCurrent ? (
                    <span className="font-semibold text-gold">{t("fbt.thisItem")}: </span>
                  ) : null}
                  <Link
                    to="/book/$bookId"
                    params={{ bookId: bid }}
                    className="font-medium hover:text-gold hover:underline"
                  >
                    {entry.book.title}
                  </Link>
                  {entry.book.author_name ? (
                    <span className="text-muted-foreground"> — {entry.book.author_name}</span>
                  ) : null}
                  <span className="ms-2 text-xs text-muted-foreground">
                    ({entry.formatLabel})
                  </span>
                </span>
                <span className="font-bold text-gold tabular-nums" dir="ltr">
                  {formatPrice(entry.price)}
                </span>
              </label>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
