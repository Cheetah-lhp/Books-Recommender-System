/**
 * Book, catalog, format, and Amazon-style recommendation data types.
 */

export type BookFormatName = "paperback" | "hardcover" | "ebook" | "audiobook";

export type BookFormatFilter = "all" | "print" | "ebook" | "audiobook";

export type BookSortOption =
  | "rating"
  | "ratings_count"
  | "trending"
  | "title"
  | "published_year"
  | "bestsellers"
  | "new_releases";

export type BookFormatOption = {
  format: BookFormatName;
  label: string;
  price: number;
  list_price: number | null;
  in_stock: boolean;
};

export type Book = {
  id: string;
  title: string;
  author_name: string;
  description: string | null;
  cover_url: string | null;
  isbn: string | null;
  isbn13?: string | null | undefined;
  published_year: number | null;
  pages: number | null;
  language: string;
  rating: number;
  ratings_count: number;
  trending_rank: number | null;
  publisher?: string | null | undefined;
  tags?: string[] | null | undefined;
  price?: number | null | undefined;
  goodreads_id?: number | null | undefined;
  format?: string | null | undefined;
  is_ebook?: boolean | undefined;
  formats?: BookFormatOption[] | undefined;
  list_price?: number | null | undefined;
  deal_badge?: string | null | undefined;
  series_name?: string | null | undefined;
};

export type BookPage = {
  books: Book[];
  total: number;
  page: number;
  limit: number;
  pages: number;
};

export type Category = {
  id: string;
  name: string;
  slug: string;
  icon: string;
  sort_order: number;
};

export type LanguageOption = {
  code: string;
  label: string;
  count: number;
};

export type PopularAuthor = {
  author_name: string;
  book_count: number;
  total_ratings: number;
  avg_rating: number;
  top_book: Book | null;
  sample_books: Book[];
};

export type AmazonRecFilterOption = {
  key: string;
  label: string;
};

export type AmazonRecsResponse = {
  frequently_bought_together: {
    books: Book[];
    total_price: number;
  };
  customers_also_viewed: Book[];
  customers_also_bought: {
    filter: string;
    available_filters: AmazonRecFilterOption[];
    books: Book[];
  };
  related_products: Book[];
};

export type BrowsingHistoryResponse = {
  keep_browsing: Book[];
  inspired_by_history: Book[];
};

export type RecordViewResponse = {
  ok: boolean;
  tracked: boolean;
  view_count: number;
};

export type FollowedAuthor = {
  id: number;
  author_name: string;
  created_at: string;
};
