from typing import List, Optional
from pydantic import BaseModel


class BookFormatOption(BaseModel):
    format: str  # "paperback" | "hardcover" | "ebook" | "audiobook"
    label: str
    price: float
    list_price: Optional[float] = None
    in_stock: bool = True


class Book(BaseModel):
    id: int
    goodreads_id: Optional[int] = None
    title: str
    author_name: str
    description: Optional[str] = None
    cover_url: Optional[str] = None
    isbn: Optional[str] = None
    isbn13: Optional[str] = None
    published_year: Optional[int] = None
    pages: Optional[int] = None
    language: str = "en"
    rating: float = 0
    ratings_count: int = 0
    publisher: Optional[str] = None
    tags: List[str] = []
    trending_rank: Optional[int] = None
    price: float = 0
    format: Optional[str] = None
    is_ebook: Optional[bool] = None
    formats: List[BookFormatOption] = []
    list_price: Optional[float] = None
    deal_badge: Optional[str] = None
    series_name: Optional[str] = None


class PaginatedBooks(BaseModel):
    data: List[Book]
    total: int
    page: int
    limit: int
    pages: int


class SampleReview(BaseModel):
    review_id: str
    user_id: int
    rating: int
    review_text: Optional[str] = None
    date_added: Optional[str] = None


class BatchBookRequest(BaseModel):
    ids: List[int]


class CategoryItem(BaseModel):
    name: str
    count: int


class LanguageOption(BaseModel):
    code: str
    label: str
    count: int


class StatsResponse(BaseModel):
    total_books: int
    total_category_tags: int
    avg_rating: float


class PopularAuthor(BaseModel):
    author_name: str
    book_count: int
    total_ratings: int
    avg_rating: float
    top_book: Optional[Book] = None
    sample_books: List[Book] = []


class PopularAuthorsResponse(BaseModel):
    items: List[PopularAuthor] = []


class AmazonRecFilterOption(BaseModel):
    key: str
    label: str


class FrequentlyBoughtTogetherSection(BaseModel):
    books: List[Book] = []
    total_price: float = 0.0


class CustomersAlsoBoughtSection(BaseModel):
    filter: str = "similar"
    available_filters: List[AmazonRecFilterOption] = []
    books: List[Book] = []


class AmazonRecsResponse(BaseModel):
    frequently_bought_together: FrequentlyBoughtTogetherSection
    customers_also_viewed: List[Book] = []
    customers_also_bought: CustomersAlsoBoughtSection
    related_products: List[Book] = []
