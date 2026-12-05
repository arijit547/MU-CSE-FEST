import { defineConfig } from "vite";

const BACKEND_ROUTES = [
  "/scenarios",
  "/services",
  "/changes",
  "/incidents",
  "/history",
  "/control",
  "/calibration",
  "/platform",
  "/telemetry",
  "/health",
  "/ready",
  "/metrics",
];

export default defineConfig({
  server: {
    proxy: Object.fromEntries(BACKEND_ROUTES.map((route) => [route, "http://127.0.0.1:8765"])),
  },
});
