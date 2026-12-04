import { defineConfig } from "vite";

export default defineConfig({
  server: {
    proxy: Object.fromEntries(["/scenarios", "/incidents", "/history"].map((route) => [
      route, "http://127.0.0.1:8765",
    ])),
  },
});
