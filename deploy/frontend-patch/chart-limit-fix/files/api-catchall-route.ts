// ARAC-01.4 — Frontend patch (place at: app/api/[...slug]/route.ts)
//
// ROOT CAUSE FIXED HERE: the dashboard catch-all page app/[...slug]/page.tsx
// was answering every unknown /api/* path (e.g. /api/cron) with the dashboard
// HTML and HTTP 200 (X-Matched-Path: /[...slug]). Next.js route precedence is
// static > dynamic > catch-all, and /api/* is NOT reserved, so this route
// handler — more specific than the page catch-all for /api/* paths — now
// intercepts all unmatched API calls and answers JSON 404.
//
// Preserved by precedence: native route handlers under app/api/* (dashboard,
// session, auth/login, auth/logout) are MORE specific than [...slug] and keep
// working untouched.
//
// If BACKEND_ORIGIN is configured (single-domain mode, see next.config
// rewrites variant), /api/cron, /api/worker and /api/approve-purchase are
// rewritten to the FastAPI backend BEFORE filesystem routing, so they never
// reach this handler. Without BACKEND_ORIGIN this handler makes them fail
// loudly (404) instead of masking as a 200 HTML page.

import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

const NOT_FOUND = { error: "not_found", message: "Unknown API endpoint" };

export async function GET() {
  return NextResponse.json(NOT_FOUND, { status: 404 });
}

export async function POST() {
  return NextResponse.json(NOT_FOUND, { status: 404 });
}

export async function PUT() {
  return NextResponse.json(NOT_FOUND, { status: 404 });
}

export async function PATCH() {
  return NextResponse.json(NOT_FOUND, { status: 404 });
}

export async function DELETE() {
  return NextResponse.json(NOT_FOUND, { status: 404 });
}
