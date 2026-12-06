// ARAC-01.4 — Frontend patch (OPTIONAL single-domain mode).
//
// Merge into the existing next.config.ts/mjs ONLY if you want the backend
// endpoints reachable through the frontend domain (aracbot.vercel.app):
//
//   cron-job.org/QStash/UI  ──>  aracbot.vercel.app/api/cron
//                                 └─(beforeFiles rewrite)──> FastAPI backend
//
// beforeFiles runs BEFORE filesystem routing, so native frontend routes
// (/api/dashboard, /api/session, /api/auth/*) are untouched and the
// app/api/[...slug] 404 handler is never consulted for the three mapped
// paths. Vercel external rewrites preserve method, body and headers
// (required by the QStash signature, which hashes the raw body).
//
// RECOMMENDED DEFAULT (simpler, fewer hops): skip this file entirely and
// point cron-job.org / PUBLIC_BASE_URL directly at the backend project URL —
// the signed QStash path then never crosses the frontend. Use this rewrite
// variant only if a single public domain is a hard requirement.
//
// Behavior with BACKEND_ORIGIN unset: no rewrites are registered, so
// /api/cron answers 404 JSON (from app/api/[...slug]/route.ts) — a loud
// failure instead of the masked 200 HTML.

const BACKEND_ORIGIN = process.env.BACKEND_ORIGIN; // e.g. https://aracbot-backend.vercel.app

const BACKEND_PROXY_PATHS = ["/api/cron", "/api/worker", "/api/approve-purchase"];

/** @type {import('next').NextConfig} */
const nextConfig = {
  async rewrites() {
    if (!BACKEND_ORIGIN) {
      return [];
    }
    return {
      beforeFiles: BACKEND_PROXY_PATHS.map((source) => ({
        source,
        destination: `${BACKEND_ORIGIN}${source}`,
      })),
    };
  },
};

export default nextConfig;
