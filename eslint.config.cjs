const js = require("@eslint/js");
const globals = require("globals");

module.exports = [
  { ignores: ["dist/**", "data/**", ".venv/**"] },
  js.configs.recommended,
  {
    files: ["*.js"],
    languageOptions: {
      sourceType: "script",
      globals: globals.browser,
    },
  },
  {
    files: ["ui.js"],
    languageOptions: { globals: { QuotaCharts: "readonly" } },
  },
  {
    files: ["tasks.js"],
    languageOptions: { globals: { token: "writable", QuotaNavigation: "readonly" } },
  },
  {
    files: ["chart-data.js"],
    languageOptions: { globals: { module: "readonly" } },
  },
  {
    files: ["*.cjs"],
    languageOptions: { globals: globals.node },
  },
  {
    rules: {
      "no-unused-vars": ["error", { argsIgnorePattern: "^_", caughtErrors: "none" }],
      "no-empty": ["error", { allowEmptyCatch: true }],
      eqeqeq: ["error", "always", { null: "ignore" }],
    },
  },
];
