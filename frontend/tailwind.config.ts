import type { Config } from "tailwindcss";

// Tokens live in src/styles/tokens.css as RGB channels so Tailwind's opacity modifiers work
// (e.g. bg-success/12 for status badges). Values: docs/product/design-system.md.
const token = (name: string) => `rgb(var(--${name}) / <alpha-value>)`;

export default {
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  // Theme is chosen by data-theme on <html>; dark is the default (no attribute needed).
  darkMode: ["selector", '[data-theme="dark"]'],
  theme: {
    // 640 / 768 / 1024 / 1280 (design-system.md, Layout dimensions).
    screens: { sm: "640px", md: "768px", lg: "1024px", xl: "1280px" },
    extend: {
      colors: {
        bg: token("bg"),
        surface: {
          DEFAULT: token("surface"),
          raised: token("surface-raised"),
          hover: token("surface-hover"),
        },
        border: { DEFAULT: token("border"), strong: token("border-strong") },
        fg: {
          DEFAULT: token("text"),
          muted: token("text-muted"),
          subtle: token("text-subtle"),
        },
        accent: {
          DEFAULT: token("accent"),
          hover: token("accent-hover"),
          fg: token("accent-fg"),
        },
        focus: token("focus"),
        success: token("success"),
        warning: token("warning"),
        danger: { DEFAULT: token("danger"), fg: token("danger-fg") },
        info: token("info"),
        neutral: token("neutral-dot"),
      },
      fontFamily: {
        sans: ['"Inter Variable"', "Inter", "system-ui", "sans-serif"],
        mono: ['"JetBrains Mono"', "ui-monospace", "monospace"],
      },
      fontSize: {
        // Editorial display sizes: fluid, tight, set with Inter's optical-size axis.
        "display-xl": [
          "clamp(2.75rem, 5.3vw, 4.75rem)",
          { lineHeight: "0.92", letterSpacing: "-0.045em", fontWeight: "580" },
        ],
        "display-lg": [
          "clamp(2.25rem, 5.6vw, 4.5rem)",
          { lineHeight: "0.98", letterSpacing: "-0.04em", fontWeight: "580" },
        ],
        "display-md": [
          "clamp(1.75rem, 3.6vw, 2.75rem)",
          { lineHeight: "1.05", letterSpacing: "-0.03em", fontWeight: "580" },
        ],
        // Application page titles.
        title: ["28px", { lineHeight: "34px", letterSpacing: "-0.025em", fontWeight: "600" }],
        display: ["28px", { lineHeight: "34px", letterSpacing: "-0.025em", fontWeight: "600" }],
        h1: ["22px", { lineHeight: "30px", letterSpacing: "-0.02em", fontWeight: "600" }],
        h2: ["17px", { lineHeight: "24px", letterSpacing: "-0.01em", fontWeight: "600" }],
        lead: ["19px", { lineHeight: "30px", letterSpacing: "-0.01em" }],
        body: ["14px", { lineHeight: "22px" }],
        answer: ["17px", { lineHeight: "29px", letterSpacing: "-0.005em" }],
        small: ["13px", { lineHeight: "20px" }],
        caption: ["12px", { lineHeight: "16px", fontWeight: "500" }],
        mono: ["13px", { lineHeight: "20px" }],
      },
      // 4 px controls and badges, 8 px floating layers, 12 px the product specimen.
      borderRadius: { DEFAULT: "4px", md: "4px", lg: "8px", xl: "12px" },
      boxShadow: { float: "var(--shadow-float)" },
      width: { sidebar: "240px", rail: "64px" },
      height: { header: "56px" },
      maxWidth: { content: "1120px", reading: "680px" },
      transitionTimingFunction: { DEFAULT: "cubic-bezier(0.2, 0.7, 0.2, 1)" },
      // Status and badge backgrounds: the status colour at 12% (design-system.md).
      opacity: { 12: "0.12" },
      transitionDuration: { DEFAULT: "120ms" },
      keyframes: {
        pulse: { "0%,100%": { opacity: "1" }, "50%": { opacity: ".4" } },
        shimmer: {
          "0%": { opacity: ".6" },
          "50%": { opacity: "1" },
          "100%": { opacity: ".6" },
        },
      },
      animation: {
        pulse: "pulse 1.5s ease-in-out infinite",
        shimmer: "shimmer 1.5s ease-in-out infinite",
      },
    },
  },
  plugins: [],
} satisfies Config;
