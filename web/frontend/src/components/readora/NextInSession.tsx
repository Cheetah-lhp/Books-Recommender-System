import { BookCarousel } from "@/components/readora/BookCarousel";
import { useI18n } from "@/lib/i18n";
import { useSessionRecommendations } from "@/lib/recommend";

/**
 * "You might like" row (session model). Renders nothing until the backend has at least one session event
 * and the session model returned books, so cold visitors and model outages leave the page unchanged.
 */
export function NextInSession({ className }: { className?: string }) {
  const { t } = useI18n();
  const { data } = useSessionRecommendations(20);
  const books = data?.books ?? [];
  if (books.length === 0) return null;

  const reason = books.find((b) => b.why)?.why;
  const subtitle = [reason, data?.degraded ? t("store.nextInSessionDegraded") : null]
    .filter(Boolean)
    .join(" · ");

  return (
    <div className={className}>
      <BookCarousel
        title={t("store.nextInSession")}
        subtitle={subtitle || undefined}
        books={books}
      />
    </div>
  );
}
