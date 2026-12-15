import { splitAuthorNames } from "./authors";
import type { Book, BookFormatName, BookFormatOption } from "./types";

function round2(val: number): number {
  return Number(val.toFixed(2));
}

export function computeDeterministicBasePrice(
  bookId: string | number,
  rawPrice?: number | null,
): number {
  if (typeof rawPrice === "number" && Number.isFinite(rawPrice) && rawPrice > 0) {
    return round2(rawPrice);
  }
  const str = String(bookId).trim();
  if (str.length === 0) return 14.99;
  const n = Number(str);
  if (!Number.isFinite(n) || n < 0) return 14.99;
  return round2(((Math.trunc(n) * 37) % 30) + 9.99);
}

export function buildFallbackFormats(
  _bookId: string | number,
  basePrice: number,
  _isEbook?: boolean,
): BookFormatOption[] {
  const paperback = round2(basePrice > 0 ? basePrice : 14.99);
  const hardcover = round2(paperback * 1.45);
  const ebook = round2(Math.max(4.99, paperback * 0.65));
  const audiobook = round2(paperback * 1.25);

  return [
    {
      format: "paperback",
      label: "Paperback",
      price: paperback,
      list_price: round2(paperback * 1.25),
      in_stock: true,
    },
    {
      format: "hardcover",
      label: "Hardcover",
      price: hardcover,
      list_price: round2(hardcover * 1.25),
      in_stock: true,
    },
    {
      format: "ebook",
      label: "Kindle eBook",
      price: ebook,
      list_price: round2(ebook * 1.25),
      in_stock: true,
    },
    {
      format: "audiobook",
      label: "Audiobook",
      price: audiobook,
      list_price: round2(audiobook * 1.25),
      in_stock: true,
    },
  ];
}

function isValidFormatName(value: unknown): value is BookFormatName {
  return (
    value === "paperback" ||
    value === "hardcover" ||
    value === "ebook" ||
    value === "audiobook"
  );
}

export function getFormatOption(
  book: Book | undefined,
  format?: string | null,
): BookFormatOption | undefined {
  if (!book || !Array.isArray(book.formats) || book.formats.length === 0) {
    return undefined;
  }
  const target = (format ?? "").toLowerCase();
  if (!target) return book.formats[0];
  return book.formats.find((opt) => opt.format.toLowerCase() === target);
}

export function getFormatPrice(book: Book | undefined, format?: string | null): number {
  if (!book) return 14.99;
  const opt = getFormatOption(book, format);
  if (opt && Number.isFinite(opt.price) && opt.price > 0) {
    return round2(opt.price);
  }
  const base = computeDeterministicBasePrice(book.id, book.price);
  switch ((format ?? "paperback").toLowerCase()) {
    case "hardcover":
      return round2(base * 1.45);
    case "ebook":
      return round2(Math.max(4.99, base * 0.65));
    case "audiobook":
      return round2(base * 1.25);
    default:
      return base;
  }
}

export function normalizeBook(raw: Record<string, unknown>): Book {
  const rawId = raw["id"] ?? raw["book_id"] ?? "";
  const id = String(rawId);
  const rawPrice = raw["price"] != null ? Number(raw["price"]) : null;
  const price = computeDeterministicBasePrice(id, rawPrice);
  const isEbook = typeof raw["is_ebook"] === "boolean" ? raw["is_ebook"] : undefined;

  let formats: BookFormatOption[] | undefined;
  if (Array.isArray(raw["formats"]) && raw["formats"].length > 0) {
    const parsed: BookFormatOption[] = [];
    for (const item of raw["formats"]) {
      if (item && typeof item === "object") {
        const rec = item as Record<string, unknown>;
        const fmt = rec["format"];
        if (isValidFormatName(fmt)) {
          const optPrice = Number(rec["price"] ?? 0);
          parsed.push({
            format: fmt,
            label: String(rec["label"] ?? fmt),
            price: Number.isFinite(optPrice) && optPrice > 0 ? round2(optPrice) : price,
            list_price:
              rec["list_price"] != null && Number.isFinite(Number(rec["list_price"]))
                ? round2(Number(rec["list_price"]))
                : null,
            in_stock: rec["in_stock"] !== false,
          });
        }
      }
    }
    if (parsed.length > 0) formats = parsed;
  }
  if (!formats) {
    formats = buildFallbackFormats(id, price, isEbook);
  }

  const rawListPrice = raw["list_price"] != null ? Number(raw["list_price"]) : null;
  const listPrice =
    rawListPrice != null && Number.isFinite(rawListPrice) && rawListPrice > 0
      ? round2(rawListPrice)
      : round2(price * 1.25);

  const authorName = String(raw["author_name"] ?? "");
  const authorsFromApi = Array.isArray(raw["authors"])
    ? raw["authors"].map((a) => String(a).trim()).filter((a) => a.length > 0)
    : [];
  const authors = authorsFromApi.length > 0 ? authorsFromApi : splitAuthorNames(authorName);

  return {
    id,
    title: String(raw["title"] ?? ""),
    author_name: authorName,
    authors,
    description: raw["description"] != null ? String(raw["description"]) : null,
    cover_url: raw["cover_url"] != null ? String(raw["cover_url"]) : null,
    isbn: raw["isbn"] != null ? String(raw["isbn"]) : null,
    isbn13: raw["isbn13"] != null ? String(raw["isbn13"]) : null,
    published_year:
      raw["published_year"] != null && Number.isFinite(Number(raw["published_year"]))
        ? Number(raw["published_year"])
        : null,
    pages:
      raw["pages"] != null && Number.isFinite(Number(raw["pages"]))
        ? Number(raw["pages"])
        : null,
    language: String(raw["language"] ?? "en"),
    rating: Number(raw["rating"] ?? 0),
    ratings_count: Number(raw["ratings_count"] ?? 0),
    trending_rank:
      raw["trending_rank"] != null && Number.isFinite(Number(raw["trending_rank"]))
        ? Number(raw["trending_rank"])
        : null,
    publisher: raw["publisher"] != null ? String(raw["publisher"]) : null,
    tags: Array.isArray(raw["tags"]) ? raw["tags"].map((t) => String(t)) : [],
    price,
    goodreads_id:
      raw["goodreads_id"] != null && Number.isFinite(Number(raw["goodreads_id"]))
        ? Number(raw["goodreads_id"])
        : null,
    format: raw["format"] != null ? String(raw["format"]) : null,
    is_ebook: isEbook,
    formats,
    list_price: listPrice,
    deal_badge: raw["deal_badge"] != null ? String(raw["deal_badge"]) : null,
    series_name: raw["series_name"] != null ? String(raw["series_name"]) : null,
  };
}
