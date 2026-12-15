import {
  computeDeterministicBasePrice,
  getFormatPrice as resolveBookFormatPrice,
  normalizeBook,
} from "@/features/books/api";
import type { Book, BookFormatName } from "@/features/books/types";
import { authFetch } from "@/lib/auth-api";
import { getOrCreateSessionId, recordMediumEvent } from "@/lib/recommend";

export type CartItem = {
  id: string;
  book_id: string;
  quantity: number;
  format?: BookFormatName | string | undefined;
  book?: Book | undefined;
};

export type WishlistItem = {
  id: string;
  book_id: string;
  created_at: string;
  book?: Book | undefined;
};

export type OrderItem = {
  id: string;
  order_id: string;
  book_id: string;
  format?: string | undefined;
  quantity: number;
  price_at_purchase: number;
  book?: Book | undefined;
};

export type OrderStatus = "pending" | "processing" | "shipped" | "delivered" | "cancelled";

export type Order = {
  id: string;
  user_id: string;
  status: OrderStatus;
  total_amount: number;
  shipping_address: string;
  created_at: string;
  updated_at: string;
  items?: OrderItem[] | undefined;
};

const LOCAL_CART_KEY = "brs_local_cart";
const LOCAL_WISHLIST_KEY = "brs_local_wishlist";
const LOCAL_ORDERS_KEY = "brs_local_orders";

function cartKey(userId: string | null) {
  return userId ? `${LOCAL_CART_KEY}:${userId}` : LOCAL_CART_KEY;
}
function ordersKey(userId: string) {
  return `${LOCAL_ORDERS_KEY}:${userId}`;
}

export function getDeterministicBasePrice(book: Pick<Book, "id" | "price">): number {
  return computeDeterministicBasePrice(book.id, book.price);
}

export function getFormatPrice(book: Book | undefined, format?: string | null): number {
  return resolveBookFormatPrice(book, format);
}

export function getCartItemUnitPrice(item: CartItem): number {
  return resolveBookFormatPrice(item.book, item.format ?? "paperback");
}

function normalizeOrderStatus(status: unknown): OrderStatus {
  const s = String(status ?? "pending").toLowerCase();
  if (
    s === "pending" ||
    s === "processing" ||
    s === "shipped" ||
    s === "delivered" ||
    s === "cancelled"
  ) {
    return s;
  }
  return "pending";
}

function normalizeServerOrder(raw: Record<string, unknown>, fallbackUserId: string): Order {
  const orderId = String(raw["id"] ?? "");
  const rawItems = Array.isArray(raw["items"]) ? raw["items"] : [];
  const items: OrderItem[] = rawItems
    .filter((entry): entry is Record<string, unknown> => Boolean(entry && typeof entry === "object"))
    .map((entry, idx) => {
      const bookRaw = entry["book"];
      return {
        id: String(entry["id"] ?? `${orderId}-item-${idx}`),
        order_id: String(entry["order_id"] ?? orderId),
        book_id: String(entry["book_id"] ?? ""),
        format: entry["format"] != null ? String(entry["format"]) : "paperback",
        quantity: Math.max(1, Number(entry["quantity"] ?? 1)),
        price_at_purchase: Number(entry["price_at_purchase"] ?? 14.99),
        book:
          bookRaw && typeof bookRaw === "object"
            ? normalizeBook(bookRaw as Record<string, unknown>)
            : undefined,
      };
    });

  return {
    id: orderId,
    user_id: String(raw["user_id"] ?? fallbackUserId),
    status: normalizeOrderStatus(raw["status"]),
    total_amount: Number(raw["total_amount"] ?? 0),
    shipping_address: String(raw["shipping_address"] ?? ""),
    created_at: String(raw["created_at"] ?? new Date().toISOString()),
    updated_at: String(raw["updated_at"] ?? raw["created_at"] ?? new Date().toISOString()),
    items,
  };
}

export async function fetchBooksBatch(bookIds: (string | number)[]): Promise<Record<string, Book>> {
  const numericIds = Array.from(
    new Set(
      bookIds
        .map((id) => String(id).trim())
        .filter((s) => s.length > 0)
        .map((s) => Number(s))
        .filter((n) => Number.isInteger(n) && n >= 0),
    ),
  );
  if (numericIds.length === 0) return {};

  const map: Record<string, Book> = {};
  for (let i = 0; i < numericIds.length; i += 100) {
    const chunk = numericIds.slice(i, i + 100);
    try {
      const res = await fetch("/api/books/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids: chunk }),
      });
      if (!res.ok) continue;
      const rows = (await res.json()) as Record<string, unknown>[];
      if (!Array.isArray(rows)) continue;
      for (const raw of rows) {
        if (raw && typeof raw === "object") {
          const normalized = normalizeBook(raw);
          if (normalized.id.length > 0) {
            map[normalized.id] = normalized;
          }
        }
      }
    } catch {
      /* ignore failed chunk */
    }
  }
  return map;
}

export function getLocalCart(userId: string | null = null): CartItem[] {
  try {
    const data = localStorage.getItem(cartKey(userId));
    return data ? (JSON.parse(data) as CartItem[]) : [];
  } catch {
    return [];
  }
}

export function saveLocalCart(items: CartItem[], userId: string | null = null) {
  try {
    localStorage.setItem(cartKey(userId), JSON.stringify(items));
    window.dispatchEvent(new Event("cart_updated"));
  } catch {
    /* ignore */
  }
}

export async function fetchUserCart(userId: string | null): Promise<CartItem[]> {
  const rawItems = getLocalCart(userId);
  if (rawItems.length === 0) return [];
  const booksMap = await fetchBooksBatch(rawItems.map((i) => i.book_id));
  return rawItems.map((item) => ({
    ...item,
    format: item.format ?? "paperback",
    book: booksMap[String(item.book_id)],
  }));
}

export async function addToCart(
  userId: string | null,
  bookId: string,
  quantity = 1,
  format: BookFormatName | string = "paperback",
): Promise<void> {
  const normalizedFormat = (format || "paperback").toLowerCase();
  const items = getLocalCart(userId);
  const idx = items.findIndex(
    (i) =>
      String(i.book_id) === String(bookId) &&
      (i.format ?? "paperback").toLowerCase() === normalizedFormat,
  );
  if (idx >= 0 && items[idx]) {
    items[idx]!.quantity += quantity;
    items[idx]!.format = normalizedFormat;
  } else {
    items.push({
      id: `local-${Date.now()}-${Math.random()}`,
      book_id: String(bookId),
      quantity,
      format: normalizedFormat,
    });
  }
  saveLocalCart(items, userId);
  recordMediumEvent(bookId);
}

export async function updateCartQuantity(
  userId: string | null,
  cartItemId: string,
  bookId: string,
  quantity: number,
  format?: string,
): Promise<void> {
  if (quantity <= 0) return removeFromCart(userId, cartItemId, bookId, format);
  const items = getLocalCart(userId);
  const normalizedFormat = format?.toLowerCase();
  const item =
    items.find((i) => i.id === cartItemId) ??
    items.find(
      (i) =>
        String(i.book_id) === String(bookId) &&
        (!normalizedFormat || (i.format ?? "paperback").toLowerCase() === normalizedFormat),
    );
  if (item) {
    item.quantity = quantity;
    saveLocalCart(items, userId);
  }
}

export async function removeFromCart(
  userId: string | null,
  cartItemId: string,
  bookId: string,
  format?: string,
): Promise<void> {
  const items = getLocalCart(userId);
  const hasIdMatch = items.some((i) => i.id === cartItemId);
  const normalizedFormat = format?.toLowerCase();
  const next = hasIdMatch
    ? items.filter((i) => i.id !== cartItemId)
    : items.filter(
        (i) =>
          !(
            String(i.book_id) === String(bookId) &&
            (!normalizedFormat || (i.format ?? "paperback").toLowerCase() === normalizedFormat)
          ),
      );
  saveLocalCart(next, userId);
}

export async function clearCart(userId: string | null): Promise<void> {
  saveLocalCart([], userId);
}

export function getLocalWishlist(): string[] {
  try {
    const data = localStorage.getItem(LOCAL_WISHLIST_KEY);
    return data ? (JSON.parse(data) as string[]) : [];
  } catch {
    return [];
  }
}

export function saveLocalWishlist(bookIds: string[]) {
  try {
    localStorage.setItem(LOCAL_WISHLIST_KEY, JSON.stringify(bookIds));
    window.dispatchEvent(new Event("wishlist_updated"));
  } catch {
    /* ignore */
  }
}

export async function fetchUserWishlist(userId: string | null): Promise<WishlistItem[]> {
  let rawItems: { id: string; book_id: string; created_at: string }[] = [];
  if (userId) {
    const res = await authFetch("/api/wishlist");
    if (res.ok) {
      const rows = (await res.json()) as { id: number; book_id: string }[];
      rawItems = rows.map((r) => ({
        id: String(r.id),
        book_id: String(r.book_id),
        created_at: new Date().toISOString(),
      }));
    }
  } else {
    rawItems = getLocalWishlist().map((id) => ({
      id: `local-w-${id}`,
      book_id: id,
      created_at: new Date().toISOString(),
    }));
  }
  if (!rawItems.length) return [];
  const booksMap = await fetchBooksBatch(rawItems.map((i) => i.book_id));
  return rawItems.map((item) => ({ ...item, book: booksMap[String(item.book_id)] }));
}

export async function toggleWishlist(userId: string | null, bookId: string): Promise<boolean> {
  if (userId) {
    const current = await fetchUserWishlist(userId);
    const exists = current.find((i) => String(i.book_id) === String(bookId));
    if (exists) {
      await authFetch(`/api/wishlist/${encodeURIComponent(bookId)}`, { method: "DELETE" });
      return false;
    }
    const sessionId = getOrCreateSessionId();
    const headers: Record<string, string> = { "content-type": "application/json" };
    if (sessionId) headers["X-Session-ID"] = sessionId;
    await authFetch("/api/wishlist", {
      method: "POST",
      headers,
      body: JSON.stringify({ book_id: bookId }),
    });
    return true;
  }
  const ids = getLocalWishlist();
  const strId = String(bookId);
  const idx = ids.indexOf(strId);
  if (idx >= 0) {
    ids.splice(idx, 1);
    saveLocalWishlist(ids);
    return false;
  }
  ids.push(strId);
  saveLocalWishlist(ids);
  recordMediumEvent(bookId);
  return true;
}

function saveOrderLocally(userId: string, order: Order) {
  try {
    const existing = JSON.parse(localStorage.getItem(ordersKey(userId)) || "[]") as Order[];
    const deduped = existing.filter((o) => o.id !== order.id);
    deduped.unshift(order);
    localStorage.setItem(ordersKey(userId), JSON.stringify(deduped));
  } catch {
    /* ignore */
  }
}

export async function createOrder({
  userId,
  items,
  shippingAddress,
  totalAmount,
}: {
  userId: string;
  items: CartItem[];
  shippingAddress: string;
  totalAmount: number;
}): Promise<Order> {
  const payloadItems = items.map((item) => ({
    book_id: String(item.book_id),
    format: (item.format ?? "paperback").toLowerCase(),
    quantity: item.quantity,
    price_at_purchase: getCartItemUnitPrice(item),
  }));

  try {
    const res = await authFetch("/api/users/me/orders", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        shipping_address: shippingAddress,
        items: payloadItems,
      }),
    });
    if (res.ok) {
      const raw = (await res.json()) as Record<string, unknown>;
      const serverOrder = normalizeServerOrder(raw, userId);
      const bookLookup = new Map(items.map((it) => [String(it.book_id), it.book]));
      if (serverOrder.items) {
        serverOrder.items = serverOrder.items.map((oi) => ({
          ...oi,
          book: oi.book ?? bookLookup.get(String(oi.book_id)),
        }));
      }
      await clearCart(userId);
      return serverOrder;
    }
  } catch {
    /* fallback to localStorage when offline or endpoint unavailable */
  }

  const nowTs = Date.now();
  const nowIso = new Date(nowTs).toISOString();
  const orderId = `ord-${nowTs}`;
  const localOrder: Order = {
    id: orderId,
    user_id: userId,
    status: "pending",
    total_amount: totalAmount,
    shipping_address: shippingAddress,
    created_at: nowIso,
    updated_at: nowIso,
    items: items.map((item, i) => ({
      id: `oi-${nowTs}-${i}`,
      order_id: orderId,
      book_id: String(item.book_id),
      format: (item.format ?? "paperback").toLowerCase(),
      quantity: item.quantity,
      price_at_purchase: getCartItemUnitPrice(item),
      book: item.book,
    })),
  };
  saveOrderLocally(userId, localOrder);
  await clearCart(userId);
  return localOrder;
}

export async function fetchUserOrders(userId: string): Promise<Order[]> {
  let localOrders: Order[] = [];
  try {
    localOrders = JSON.parse(localStorage.getItem(ordersKey(userId)) || "[]") as Order[];
  } catch {
    localOrders = [];
  }

  let orders: Order[] = localOrders;
  try {
    const res = await authFetch("/api/users/me/orders");
    if (res.ok) {
      const rows = (await res.json()) as Record<string, unknown>[];
      if (Array.isArray(rows)) {
        const serverOrders = rows.map((row) => normalizeServerOrder(row, userId));
        const serverIds = new Set(serverOrders.map((o) => o.id));
        const offlineOnly = localOrders.filter((o) => !serverIds.has(o.id));
        orders = [...serverOrders, ...offlineOnly];
      }
    }
  } catch {
    /* keep localOrders fallback */
  }

  const missingBookIds: string[] = [];
  for (const order of orders) {
    for (const item of order.items ?? []) {
      if (!item.book && item.book_id) {
        missingBookIds.push(String(item.book_id));
      }
    }
  }
  if (missingBookIds.length > 0) {
    const booksMap = await fetchBooksBatch(missingBookIds);
    orders = orders.map((order) => ({
      ...order,
      items: (order.items ?? []).map((item) => ({
        ...item,
        book: item.book ?? booksMap[String(item.book_id)],
      })),
    }));
  }

  return orders;
}

export function formatPrice(amount: number): string {
  return new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(amount);
}
