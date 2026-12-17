// Lint for the console and inspector pages (DX-009). Their code runs in a browser with
// no build step, so this checks the files as served. no-unsanitized: memory text can
// hold anything an attacker wrote, so nothing may be parsed as HTML.
import js from "@eslint/js";
import nounsanitized from "eslint-plugin-no-unsanitized";
import globals from "globals";

export default [
  {
    files: ["src/memory_layer/console/*.js", "src/memory_layer/inspector/*.js"],
    ...js.configs.recommended,
    languageOptions: { ecmaVersion: 2022, sourceType: "script", globals: { ...globals.browser } },
    plugins: { "no-unsanitized": nounsanitized },
    rules: {
      ...js.configs.recommended.rules,
      "no-unsanitized/method": "error",
      "no-unsanitized/property": "error",
      "no-implied-eval": "error",
      "no-new-func": "error",
      eqeqeq: ["error", "smart"],
      // `catch (_) {}`: a failure that is shown elsewhere or doesn't matter.
      "no-empty": ["error", { allowEmptyCatch: true }],
      // Each page defines its own helpers (when, el): fine over a browser global.
      "no-redeclare": ["error", { builtinGlobals: false }],
      "no-unused-vars": ["error", { caughtErrors: "none", argsIgnorePattern: "^_" }],
    },
  },
];
