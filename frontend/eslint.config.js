import js from "@eslint/js";
import jsxA11y from "eslint-plugin-jsx-a11y";
import reactHooks from "eslint-plugin-react-hooks";
import globals from "globals";
import tseslint from "typescript-eslint";

export default tseslint.config(
  { ignores: ["dist", "coverage", "playwright-report", "test-results", "src/api/schema.d.ts"] },
  {
    files: ["**/*.{ts,tsx}"],
    extends: [js.configs.recommended, ...tseslint.configs.strict, jsxA11y.flatConfigs.recommended],
    languageOptions: { ecmaVersion: 2022, globals: { ...globals.browser, ...globals.node } },
    plugins: { "react-hooks": reactHooks },
    rules: {
      ...reactHooks.configs.recommended.rules,
      "@typescript-eslint/consistent-type-imports": ["error", { fixStyle: "inline-type-imports" }],
      "@typescript-eslint/no-unused-vars": [
        "error",
        { argsIgnorePattern: "^_", varsIgnorePattern: "^_" },
      ],
      // Security rules for the frontend (frontend-architecture.md, Security rules).
      "no-restricted-syntax": [
        "error",
        {
          selector: "JSXAttribute[name.name='dangerouslySetInnerHTML']",
          message:
            "Render text only: no dangerouslySetInnerHTML (document and model content is untrusted).",
        },
        {
          selector: "MemberExpression[object.name='sessionStorage']",
          message: "No sessionStorage: auth state lives in memory only.",
        },
        {
          selector: "MemberExpression[object.name='indexedDB']",
          message: "No IndexedDB: auth state lives in memory only.",
        },
      ],
      "no-restricted-properties": [
        "error",
        { object: "document", property: "write", message: "No document.write." },
      ],
    },
  },
  {
    // localStorage is allowed only for UI preferences (theme, sidebar), in these two files,
    // and for the renewal marker (a timestamp, nothing else; see src/auth/renewalMarker.ts).
    files: ["src/**/*.{ts,tsx}"],
    ignores: [
      "src/lib/theme.tsx",
      "src/lib/preferences.ts",
      "src/auth/renewalMarker.ts",
      "src/**/*.test.{ts,tsx}",
      "src/test/**",
    ],
    rules: {
      "no-restricted-globals": [
        "error",
        {
          name: "localStorage",
          message: "Use src/lib/preferences.ts (UI preferences only).",
        },
      ],
      "no-restricted-properties": [
        "error",
        {
          object: "window",
          property: "localStorage",
          message: "Use src/lib/preferences.ts (UI preferences only).",
        },
        { object: "document", property: "write", message: "No document.write." },
      ],
    },
  },
  {
    // One configured zod for the whole app: see src/lib/zod.ts (no eval under the CSP).
    files: ["src/**/*.{ts,tsx}"],
    ignores: ["src/lib/zod.ts"],
    rules: {
      "no-restricted-imports": [
        "error",
        { paths: [{ name: "zod", message: 'Import { z } from "@/lib/zod" instead.' }] },
      ],
    },
  },
  {
    // Tests assert on known fixtures and inspect browser storage to prove it holds no secrets.
    files: ["src/**/*.test.{ts,tsx}", "src/test/**", "tests/e2e/**"],
    rules: {
      "@typescript-eslint/no-non-null-assertion": "off",
      "@typescript-eslint/no-dynamic-delete": "off",
      "no-restricted-syntax": "off",
    },
  },
);
