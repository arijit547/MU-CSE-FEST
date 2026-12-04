export async function request<T>(path: string, body?: object): Promise<T> {
  const response = await fetch(path, body === undefined ? undefined : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const text = await response.text();
  let result: unknown = null;
  if (text) {
    try {
      result = JSON.parse(text);
    } catch {
      if (!response.ok) throw new Error(`Request failed (${response.status})`);
      throw new Error("Received non-JSON response from server.");
    }
  }
  if (!response.ok) {
    const obj = result && typeof result === "object" ? (result as Record<string, unknown>) : null;
    const issue = typeof obj?.error === "string" ? `${obj.error} · ` : "";
    const detail = Array.isArray(obj?.detail)
      ? obj.detail.map((item) => (item && typeof item === "object" && "msg" in item ? String(item.msg) : String(item))).join("; ")
      : typeof obj?.detail === "string" ? obj.detail : undefined;
    const message = typeof obj?.message === "string" ? obj.message : detail ?? `Request failed (${response.status})`;
    throw new Error(issue + message);
  }
  return result as T;
}

const number = new Intl.NumberFormat("en");
const bst = new Intl.DateTimeFormat("en-GB", {
  timeZone: "Asia/Dhaka", dateStyle: "medium", timeStyle: "medium",
});
export const count = (value: number) => number.format(value);
export const percent = (value: number | null, digits = 2) => value === null ? "Unavailable" : `${(value * 100).toFixed(digits)}%`;
export const time = (value: string) => `${bst.format(new Date(value))} BST`;
