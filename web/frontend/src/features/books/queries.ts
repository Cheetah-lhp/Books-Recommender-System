import { queryOptions } from "@tanstack/react-query";
import { apiFetch } from "@/shared/api/client";
import { categorySearchTerms } from "@/lib/categories";
import type {
  AmazonRecFilterOption,
  AmazonRecsResponse,
  Book,
  BookFormatFilter,
  BookPage,
  BookSortOption,
  LanguageOption,
  PopularAuthor,
} from "./types";
import { normalizeBook } from "./api";

export const trendingBooksQuery = queryOptions({
  queryKey: ["books", "trending"],
  queryFn: async (): Promise<Book[]> => {
    try {
      const data = await apiFetch<Record<string, unknown>[]>("/books/trending?limit=10");
      return data.map(normalizeBook);
    } catch (err) {
      console.warn("[trendingBooksQuery] Fallback to empty list:", err);
      return [];
    }
  },
  staleTime: 5 * 60 * 1000,
});

export const topRatedQuery = queryOptions({
  queryKey: ["books", "top-rated"],
  queryFn: async (): Promise<Book[]> => {
    try {
      const data = await apiFetch<Record<string, unknown>[]>("/books/top-rated?limit=20");
      return data.map(normalizeBook);
    } catch (err) {
      console.warn("[topRatedQuery] Fallback to empty list:", err);
      return [];
    }
  },
  staleTime: 5 * 60 * 1000,
});

export const allBooksQuery = queryOptions({
  queryKey: ["books", "all"],
  queryFn: async (): Promise<Book[]> => {
    try {
      const data = await apiFetch<{ data: Record<string, unknown>[] }>("/books?limit=100&sort=rating");
      return (data.data ?? []).map(normalizeBook);
    } catch (err) {
      console.warn("[allBooksQuery] Fallback to empty list:", err);
      return [];
    }
  },
  staleTime: 5 * 60 * 1000,
});

export function bookQuery(id: string) {
  return queryOptions({
    queryKey: ["book", id],
    staleTime: 5 * 60 * 1000,
    refetchOnWindowFocus: false,
    queryFn: async () => {
      const book = await apiFetch<Record<string, unknown>>(`/books/${encodeURIComponent(id)}`);
      const categories = ((book["tags"] as string[]) ?? []).map((tag) => ({
        name: tag,
        slug: tag.toLowerCase().replace(/\s+/g, "-"),
      }));
      return { book: normalizeBook(book), categories };
    },
  });
}

export function similarBooksQuery(bookId: string, preferredTags: string[] = []) {
  return queryOptions({
    queryKey: ["books", "similar", bookId, preferredTags],
    staleTime: 3 * 60 * 1000,
    refetchOnWindowFocus: false,
    queryFn: async (): Promise<Book[]> => {
      try {
        const params = new URLSearchParams({ limit: "8" });
        const normalizedPreferences = Array.from(
          new Set(preferredTags.flatMap((tag) => categorySearchTerms(tag))),
        ).slice(0, 20);
        for (const tag of normalizedPreferences) params.append("preferred_tags", tag);
        const data = await apiFetch<Record<string, unknown>[]>(
          `/books/${encodeURIComponent(bookId)}/similar?${params.toString()}`,
        );
        return data.map(normalizeBook);
      } catch {
        return [];
      }
    },
  });
}

export function availableLanguagesQuery(minBooks = 20) {
  return queryOptions({
    queryKey: ["books", "languages", minBooks],
    queryFn: async (): Promise<LanguageOption[]> => {
      try {
        return await apiFetch<LanguageOption[]>(`/books/languages?min_books=${minBooks}`);
      } catch {
        return [{ code: "en", label: "English", count: 0 }];
      }
    },
    staleTime: 10 * 60 * 1000,
  });
}

export function booksFilteredPageQuery(opts: {
  page?: number | undefined;
  limit?: number | undefined;
  format?: BookFormatFilter | undefined;
  sort?: BookSortOption | undefined;
  category?: string | undefined;
  author?: string | undefined;
  q?: string | undefined;
  minRating?: number | undefined;
  language?: string | undefined;
} = {}) {
  const page = Math.max(1, opts.page ?? 1);
  const limit = Math.min(100, Math.max(1, opts.limit ?? 24));
  const format = opts.format ?? "all";
  const sort = opts.sort ?? "rating";

  return queryOptions({
    queryKey: ["books", "filtered", page, limit, format, sort, opts.category, opts.author, opts.q, opts.minRating, opts.language],
    queryFn: async (): Promise<BookPage> => {
      const params = new URLSearchParams({
        page: String(page),
        limit: String(limit),
        sort,
      });
      if (format !== "all") params.set("format", format);
      if (opts.category) params.set("category", opts.category);
      if (opts.author) params.set("author", opts.author);
      if (opts.q) params.set("q", opts.q);
      if (opts.minRating != null) params.set("min_rating", String(opts.minRating));
      if (opts.language) params.append("language", opts.language);

      const result = await apiFetch<{
        data?: Record<string, unknown>[];
        total?: number;
        page?: number;
        limit?: number;
        pages?: number;
      }>(`/books?${params.toString()}`);

      return {
        books: (result.data ?? []).map(normalizeBook),
        total: result.total ?? 0,
        page: result.page ?? page,
        limit: result.limit ?? limit,
        pages: result.pages ?? 1,
      };
    },
    staleTime: 3 * 60 * 1000,
  });
}

export function newReleasesQuery(limit = 12, format: BookFormatFilter = "all") {
  const safeLimit = Math.min(100, Math.max(1, limit));
  return queryOptions({
    queryKey: ["books", "new-releases", safeLimit, format],
    queryFn: async (): Promise<Book[]> => {
      try {
        const params = new URLSearchParams({
          limit: String(safeLimit),
          sort: "new_releases",
        });
        if (format !== "all") params.set("format", format);
        const result = await apiFetch<{ data?: Record<string, unknown>[] }>(`/books?${params.toString()}`);
        return (result.data ?? []).map(normalizeBook);
      } catch (err) {
        console.warn("[newReleasesQuery] Fallback to empty list:", err);
        return [];
      }
    },
    staleTime: 5 * 60 * 1000,
  });
}

export function bestsellersQuery(limit = 12, format: BookFormatFilter = "all") {
  const safeLimit = Math.min(100, Math.max(1, limit));
  return queryOptions({
    queryKey: ["books", "bestsellers", safeLimit, format],
    queryFn: async (): Promise<Book[]> => {
      try {
        const params = new URLSearchParams({
          limit: String(safeLimit),
          sort: "bestsellers",
        });
        if (format !== "all") params.set("format", format);
        const result = await apiFetch<{ data?: Record<string, unknown>[] }>(`/books?${params.toString()}`);
        return (result.data ?? []).map(normalizeBook);
      } catch (err) {
        console.warn("[bestsellersQuery] Fallback to empty list:", err);
        return [];
      }
    },
    staleTime: 5 * 60 * 1000,
  });
}

export function authorBooksSortedQuery(
  authorName: string,
  sort: BookSortOption = "rating",
  format: BookFormatFilter = "all",
) {
  const name = authorName.trim();
  return queryOptions({
    queryKey: ["books", "author-sorted", name, sort, format],
    enabled: name.length > 0,
    queryFn: async (): Promise<Book[]> => {
      const params = new URLSearchParams({
        limit: "100",
        sort,
        author: name,
      });
      if (format !== "all") params.set("format", format);
      const data = await apiFetch<{ data?: Record<string, unknown>[] }>(`/books?${params.toString()}`);
      return (data.data ?? []).map(normalizeBook);
    },
    staleTime: 3 * 60 * 1000,
  });
}

export function popularAuthorsQuery(limit = 12) {
  const safeLimit = Math.min(50, Math.max(1, limit));
  return queryOptions({
    queryKey: ["books", "popular-authors", safeLimit],
    queryFn: async (): Promise<PopularAuthor[]> => {
      try {
        const result = await apiFetch<{ items?: Record<string, unknown>[] }>(
          `/books/popular-authors?limit=${safeLimit}`,
        );
        return (result.items ?? []).map((item) => {
          const topBookRaw = item["top_book"];
          const sampleRaw = Array.isArray(item["sample_books"]) ? item["sample_books"] : [];
          return {
            author_name: String(item["author_name"] ?? ""),
            book_count: Number(item["book_count"] ?? 0),
            total_ratings: Number(item["total_ratings"] ?? 0),
            avg_rating: Number(item["avg_rating"] ?? 0),
            top_book:
              topBookRaw && typeof topBookRaw === "object"
                ? normalizeBook(topBookRaw as Record<string, unknown>)
                : null,
            sample_books: sampleRaw
              .filter((b): b is Record<string, unknown> => Boolean(b && typeof b === "object"))
              .map(normalizeBook),
          };
        });
      } catch (err) {
        console.warn("[popularAuthorsQuery] Fallback to empty list:", err);
        return [];
      }
    },
    staleTime: 5 * 60 * 1000,
  });
}

function emptyAmazonRecs(alsoBoughtFilter: string): AmazonRecsResponse {
  return {
    frequently_bought_together: { books: [], total_price: 0 },
    customers_also_viewed: [],
    customers_also_bought: {
      filter: alsoBoughtFilter,
      available_filters: [],
      books: [],
    },
    related_products: [],
  };
}

export function amazonRecsQuery(
  bookId: string,
  alsoBoughtFilter = "similar",
  limit = 24,
) {
  const safeLimit = Math.min(24, Math.max(1, limit));
  return queryOptions({
    queryKey: ["books", "amazon-recs", bookId, alsoBoughtFilter, safeLimit],
    enabled: bookId.trim().length > 0,
    refetchOnWindowFocus: false,
    queryFn: async (): Promise<AmazonRecsResponse> => {
      try {
        const params = new URLSearchParams({
          also_bought_filter: alsoBoughtFilter,
          limit: String(safeLimit),
        });
        const raw = await apiFetch<Record<string, unknown>>(
          `/books/${encodeURIComponent(bookId)}/amazon-recs?${params.toString()}`,
        );

        const fbtRaw =
          raw["frequently_bought_together"] && typeof raw["frequently_bought_together"] === "object"
            ? (raw["frequently_bought_together"] as Record<string, unknown>)
            : {};
        const fbtBooks = Array.isArray(fbtRaw["books"])
          ? fbtRaw["books"]
              .filter((b): b is Record<string, unknown> => Boolean(b && typeof b === "object"))
              .map(normalizeBook)
          : [];

        const alsoViewed = Array.isArray(raw["customers_also_viewed"])
          ? raw["customers_also_viewed"]
              .filter((b): b is Record<string, unknown> => Boolean(b && typeof b === "object"))
              .map(normalizeBook)
          : [];

        const alsoBoughtRaw =
          raw["customers_also_bought"] && typeof raw["customers_also_bought"] === "object"
            ? (raw["customers_also_bought"] as Record<string, unknown>)
            : {};
        const alsoBoughtBooks = Array.isArray(alsoBoughtRaw["books"])
          ? alsoBoughtRaw["books"]
              .filter((b): b is Record<string, unknown> => Boolean(b && typeof b === "object"))
              .map(normalizeBook)
          : [];
        const availableFilters: AmazonRecFilterOption[] = Array.isArray(alsoBoughtRaw["available_filters"])
          ? alsoBoughtRaw["available_filters"]
              .filter((f): f is Record<string, unknown> => Boolean(f && typeof f === "object"))
              .map((f) => ({
                key: String(f["key"] ?? ""),
                label: String(f["label"] ?? ""),
              }))
              .filter((f) => f.key.length > 0)
          : [];

        const relatedProducts = Array.isArray(raw["related_products"])
          ? raw["related_products"]
              .filter((b): b is Record<string, unknown> => Boolean(b && typeof b === "object"))
              .map(normalizeBook)
          : [];

        return {
          frequently_bought_together: {
            books: fbtBooks,
            total_price: Number(fbtRaw["total_price"] ?? 0),
          },
          customers_also_viewed: alsoViewed,
          customers_also_bought: {
            filter: String(alsoBoughtRaw["filter"] ?? alsoBoughtFilter),
            available_filters: availableFilters,
            books: alsoBoughtBooks,
          },
          related_products: relatedProducts,
        };
      } catch (err) {
        console.warn("[amazonRecsQuery] Fallback to empty response:", err);
        return emptyAmazonRecs(alsoBoughtFilter);
      }
    },
    staleTime: 3 * 60 * 1000,
  });
}
