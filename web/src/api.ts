export async function request<T>(path: string, body?: object): Promise<T> {
  const response = await fetch(path, body === undefined ? undefined : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const result = await response.json();
  if (!response.ok) {
    const issue = result.error ? `${result.error} · ` : "";
    throw new Error(issue + (result.message ?? `Request failed (${response.status})`));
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
