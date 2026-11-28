/** What a Connect button's system is read for, in the words its pages use:
 *  the connector form before and after, and the result page. */
export type ConnectCopy = {
  /** What the test read counts, one and many. */
  one: string;
  many: string;
  /** What Okwan reads, once connected. */
  reads: string;
  /** What Okwan can't do there. */
  cannot: string;
};

export const CONNECT_COPY: Record<string, ConnectCopy> = {
  gusto: { one: "payroll", many: "payrolls", reads: "its payrolls", cannot: "can't run payroll or change anything in it" },
  shopify: {
    one: "order",
    many: "orders",
    reads: "the store's orders and products",
    cannot: "can't change anything in the store, refund an order or move money",
  },
};

export function connectCopy(name: string): ConnectCopy {
  return CONNECT_COPY[name] ?? { one: "record", many: "records", reads: "it", cannot: "can't change anything in it" };
}
