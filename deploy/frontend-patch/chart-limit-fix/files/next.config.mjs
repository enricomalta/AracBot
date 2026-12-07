/** @type {import('next').NextConfig} */
const nextConfig = {
  // Type-checking re-enabled (default): a suppressed TS error hid the runtime
  // ReferenceError 'CHART_LIMIT is not defined' that reached production.
  // Do not re-add typescript.ignoreBuildErrors without a tracked decision.
  images: {
    unoptimized: true,
  },
}

export default nextConfig
