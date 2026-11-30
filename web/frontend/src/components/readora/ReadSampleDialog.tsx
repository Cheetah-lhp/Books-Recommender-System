import { useState, type ReactNode } from "react";
import { BookOpen } from "lucide-react";

import { BookCover } from "@/components/readora/BookCard";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Separator } from "@/components/ui/separator";
import type { Book } from "@/features/books/types";
import { useI18n } from "@/lib/i18n";
import { cn } from "@/lib/utils";

export type ReadSampleDialogProps = {
  book: Book;
  trigger?: ReactNode | undefined;
  open?: boolean | undefined;
  onOpenChange?: ((open: boolean) => void) | undefined;
};

type SampleFontSize = "sm" | "base" | "lg";

const FONT_CLASS_MAP = {
  sm: "text-sm leading-relaxed",
  base: "text-base leading-relaxed",
  lg: "text-lg leading-loose",
} as const satisfies Record<SampleFontSize, string>;

export function ReadSampleDialog({
  book,
  trigger,
  open,
  onOpenChange,
}: ReadSampleDialogProps) {
  const { t } = useI18n();
  const [fontSize, setFontSize] = useState<SampleFontSize>("base");

  const excerpt =
    book.description && book.description.trim().length > 0
      ? book.description.trim()
      : t("sample.noExcerpt");

  return (
    <Dialog
      {...(open !== undefined ? { open } : {})}
      {...(onOpenChange !== undefined ? { onOpenChange } : {})}
    >
      <DialogTrigger asChild>
        {trigger !== undefined ? (
          trigger
        ) : (
          <Button
            type="button"
            variant="outline"
            className="w-full rounded-full border-gold/40 hover:border-gold hover:text-gold"
          >
            <BookOpen className="h-4 w-4" />
            {t("sample.readSample")}
          </Button>
        )}
      </DialogTrigger>

      <DialogContent className="flex max-h-[85vh] max-w-2xl flex-col overflow-hidden border-border bg-card text-card-foreground">
        <DialogHeader className="pe-8 text-start">
          <DialogTitle className="font-display text-xl font-bold text-foreground sm:text-2xl">
            {book.title}
          </DialogTitle>
          <DialogDescription className="text-sm text-muted-foreground">
            {book.author_name ? `${book.author_name} · ` : ""}
            {t("sample.excerpt")}
          </DialogDescription>
        </DialogHeader>

        <div className="flex flex-col gap-4 sm:flex-row sm:items-start">
          <BookCover book={book} className="h-28 w-20 shrink-0 rounded-lg" />
          <dl className="grid flex-1 grid-cols-2 gap-x-4 gap-y-2 text-xs sm:grid-cols-3">
            <div>
              <dt className="text-muted-foreground">{t("book.published")}</dt>
              <dd className="font-semibold text-foreground">
                {book.published_year != null ? String(book.published_year) : "—"}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">{t("book.pages")}</dt>
              <dd className="font-semibold text-foreground">
                {book.pages != null ? String(book.pages) : "—"}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">{t("sample.publisher")}</dt>
              <dd className="truncate font-semibold text-foreground">
                {book.publisher ?? "—"}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">{t("sample.isbn")}</dt>
              <dd className="font-semibold text-foreground" dir="ltr">
                {book.isbn ?? book.isbn13 ?? "—"}
              </dd>
            </div>
            <div>
              <dt className="text-muted-foreground">{t("book.language")}</dt>
              <dd className="font-semibold uppercase text-foreground">
                {book.language || "en"}
              </dd>
            </div>
          </dl>
        </div>

        <Separator />

        <div className="flex items-center justify-between gap-2">
          <span className="text-xs font-medium text-muted-foreground">
            {t("sample.fontSize")}
          </span>
          <div className="inline-flex items-center gap-1 rounded-lg border border-border bg-background/70 p-1">
            {(
              [
                { key: "sm", label: "A-" },
                { key: "base", label: "A" },
                { key: "lg", label: "A+" },
              ] as const
            ).map((opt) => (
              <button
                key={opt.key}
                type="button"
                aria-pressed={fontSize === opt.key}
                onClick={() => setFontSize(opt.key)}
                className={cn(
                  "cursor-pointer rounded-md px-2.5 py-1 text-xs font-semibold transition-colors",
                  fontSize === opt.key
                    ? "bg-gold text-gold-foreground"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                {opt.label}
              </button>
            ))}
          </div>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto rounded-xl border border-border bg-background/70 p-4 sm:p-6">
          <p className={cn("whitespace-pre-line text-foreground/95", FONT_CLASS_MAP[fontSize])}>
            {excerpt}
          </p>
        </div>
      </DialogContent>
    </Dialog>
  );
}
