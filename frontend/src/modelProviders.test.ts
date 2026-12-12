import { describe, expect, it } from "vitest";
import {
  KEY_HOST_CHANGED,
  emptyForm,
  fmtContext,
  fmtOffpeak,
  fmtPrice,
  formOf,
  isOpencodeModel,
  keyFollowsNewHost,
  modelRef,
  originOf,
  providerBody,
  readableError,
  type ProviderForm,
} from "./modelProviders";

function form(over: Partial<ProviderForm> = {}): ProviderForm {
  return {
    ...emptyForm(),
    name: "qwen",
    label: "Qwen",
    baseUrl: "https://example.com/v1/",
    models: [{ id: "qwen3.8-27b", contextWindow: "262144", outputLimit: "" }],
    ...over,
  };
}

describe("providerBody", () => {
  it("builds a new provider's body, the URL's trailing slash dropped", () => {
    const out = providerBody(form({ apiKey: " sk-1 " }), true);
    expect(out).toEqual({
      body: {
        name: "qwen",
        label: "Qwen",
        base_url: "https://example.com/v1",
        models: [{ id: "qwen3.8-27b", context_window: 262144 }],
        api_key: "sk-1",
      },
    });
  });

  it("keeps the stored key when none is typed, and clears it only when asked", () => {
    const keep = providerBody(form(), false);
    expect("body" in keep && keep.body.api_key === undefined && keep.body.clear_key).toBe(
      undefined,
    );
    const clear = providerBody(form({ clearKey: true }), false);
    expect("body" in clear && clear.body.clear_key).toBe(true);
    // A new key wins over clearing; a new provider has nothing to clear.
    const both = providerBody(form({ clearKey: true, apiKey: "k" }), false);
    expect("body" in both && both.body.clear_key).toBe(undefined);
    const fresh = providerBody(form({ clearKey: true }), true);
    expect("body" in fresh && fresh.body.clear_key).toBe(undefined);
  });

  it("keeps a stored key only while the URL stays on its host", () => {
    const stored = { base_url: "https://example.com/v1", has_key: true };
    // Another path, an explicit default port or a capital letter is the same host.
    for (const baseUrl of ["https://example.com/other", "https://EXAMPLE.com:443/v1"]) {
      expect("body" in providerBody(form({ baseUrl }), false, stored)).toBe(true);
    }
    // Another host, scheme or port: the key is typed again or removed.
    for (const baseUrl of [
      "https://evil.example/v1",
      "http://example.com/v1",
      "https://example.com:8443/v1",
    ]) {
      expect(keyFollowsNewHost(form({ baseUrl }), stored)).toBe(true);
      expect(providerBody(form({ baseUrl }), false, stored)).toEqual({ error: KEY_HOST_CHANGED });
      expect("body" in providerBody(form({ baseUrl, apiKey: "k2" }), false, stored)).toBe(true);
      expect("body" in providerBody(form({ baseUrl, clearKey: true }), false, stored)).toBe(true);
    }
    // No stored key, nothing to follow.
    const keyless = { base_url: "https://example.com/v1", has_key: false };
    expect(keyFollowsNewHost(form({ baseUrl: "https://evil.example/v1" }), keyless)).toBe(false);
    expect(originOf("not a url")).toBe(null);
    expect(originOf("ftp://example.com")).toBe(null);
  });

  it.each(["https://Example.COM/v1", "http://127.0.0.1:8000/v1", "https://[::1]:8443/v1", "https://my_host.lan/v1"])(
    "accepts %s",
    (baseUrl) => {
      expect("body" in providerBody(form({ baseUrl }), true)).toBe(true);
    },
  );

  it("sends the name only when creating", () => {
    const out = providerBody(form(), false);
    expect("body" in out && out.body.name).toBe(undefined);
  });

  it.each([
    [{ name: "Qwen" }, "Name"],
    [{ name: "-q" }, "Name"],
    [{ baseUrl: "ftp://example.com" }, "http(s)"],
    [{ baseUrl: "example.com/v1" }, "http(s)"],
    [{ baseUrl: "https://user:pw@example.com/v1" }, "credentials"],
    [{ baseUrl: "https://example.com/v1?x=1" }, "query"],
    // What the browser's parser would normalize, refused as the server refuses it.
    [{ baseUrl: "https://@example.com/v1" }, "credentials"],
    [{ baseUrl: "https://evil.example\\@example.com/v1" }, "credentials"],
    [{ baseUrl: "https://example.com\\evil/v1" }, "plain name"],
    [{ baseUrl: "https://bücher.example/v1" }, "plain name"],
    [{ baseUrl: "https://example.com:0/v1" }, "1 to 65535"],
    [{ baseUrl: "https://example.com:99999/v1" }, "http(s)"],
    [{ models: [] }, "at least one model"],
    [{ models: [{ id: "a b", contextWindow: "1024", outputLimit: "" }] }, "Model id"],
    [
      {
        models: [
          { id: "m", contextWindow: "4096", outputLimit: "" },
          { id: "m", contextWindow: "4096", outputLimit: "" },
        ],
      },
      "repeats",
    ],
    [{ models: [{ id: "m", contextWindow: "512", outputLimit: "" }] }, "context window"],
    [{ models: [{ id: "m", contextWindow: "lots", outputLimit: "" }] }, "context window"],
    [{ models: [{ id: "m", contextWindow: "4096", outputLimit: "8192" }] }, "exceeds"],
    [{ models: [{ id: "m", contextWindow: "4096", outputLimit: "12" }] }, "output limit"],
    [{ apiKey: "a b" }, "API key"],
  ])("refuses %j", (over, says) => {
    const out = providerBody(form(over as Partial<ProviderForm>), true);
    expect("error" in out && out.error).toContain(says);
  });

  it("reads token counts with separators and skips blank rows", () => {
    const out = providerBody(
      form({
        models: [
          { id: "big", contextWindow: "1,048,576", outputLimit: "32_768" },
          { id: "", contextWindow: "131072", outputLimit: "" },
        ],
      }),
      true,
    );
    expect("body" in out && out.body.models).toEqual([
      { id: "big", context_window: 1048576, output_limit: 32768 },
    ]);
  });
});

describe("helpers", () => {
  it("names models as agents use them", () => {
    expect(modelRef("qwen", "qwen3.8-27b")).toBe("opencode/qwen/qwen3.8-27b");
    expect(isOpencodeModel("opencode/qwen/x")).toBe(true);
    expect(isOpencodeModel("claude-code/claude-opus-5-5")).toBe(false);
    expect(isOpencodeModel(null)).toBe(false);
  });

  it("formats context windows", () => {
    expect(fmtContext(262144)).toBe("262k");
    expect(fmtContext(1048576)).toBe("1M");
    expect(fmtContext(2_000_000)).toBe("2M");
    expect(fmtContext(512)).toBe("512");
  });

  it("fills the form from a stored provider without a key", () => {
    const f = formOf({
      name: "qwen",
      label: "Qwen",
      protocol: "openai-chat",
      base_url: "https://example.com/v1",
      models: [{ id: "m", context_window: 4096, output_limit: 1024 }],
      has_key: true,
      created_at: "",
      updated_at: "",
    });
    expect(f.models).toEqual([
      {
        id: "m",
        contextWindow: "4096",
        outputLimit: "1024",
        priceInput: "",
        priceCachedInput: "",
        priceOutput: "",
        efforts: [],
      },
    ]);
    expect(f.apiKey).toBe("");
  });
});

describe("readableError", () => {
  it("turns a 422 problem list into its messages", () => {
    const detail = JSON.stringify([
      { loc: ["body", "name"], msg: "Value error, name 'Q': lowercase letters", type: "value_error" },
    ]);
    expect(readableError(detail)).toBe("Name 'Q': lowercase letters");
  });

  it("keeps a plain message, starting it with a capital", () => {
    expect(readableError("a model provider named 'qwen' exists already")).toBe(
      "A model provider named 'qwen' exists already",
    );
    expect(readableError("")).toBe("");
  });
});

describe("prices and effort levels", () => {
  const row = { id: "deepseek-flash", contextWindow: "1048576", outputLimit: "" };

  it("sends prices and the accepted levels in order, and reads them back", () => {
    const out = providerBody(
      form({
        models: [
          { ...row, priceInput: "$0.30", priceCachedInput: "0.006", priceOutput: "1.2", efforts: ["max", "low", "high"] },
        ],
      }),
      true,
    );
    expect("body" in out && out.body.models).toEqual([
      {
        id: "deepseek-flash",
        context_window: 1048576,
        price_input: 0.3,
        price_cached_input: 0.006,
        price_output: 1.2,
        efforts: ["low", "high", "max"],
      },
    ]);
    const back = formOf({
      name: "deepseek",
      label: "",
      protocol: "openai-chat",
      base_url: "https://example.com/v1",
      models: [{ id: "deepseek-flash", context_window: 1048576, price_input: 0.3, price_output: 1.2, efforts: ["high"] }],
      has_key: false,
      created_at: "",
      updated_at: "",
    });
    expect(back.models[0]).toMatchObject({ priceInput: "0.3", priceCachedInput: "", priceOutput: "1.2", efforts: ["high"] });
  });

  it.each([
    [{ priceInput: "0.3" }, "both the input and the output price"],
    [{ priceOutput: "1.2" }, "both the input and the output price"],
    [{ priceCachedInput: "0.006" }, "needs the input and output prices"],
    [{ priceInput: "cheap", priceOutput: "1" }, "US dollars per million tokens"],
    [{ priceInput: "-1", priceOutput: "1" }, "US dollars per million tokens"],
  ])("refuses %j", (over, says) => {
    const out = providerBody(form({ models: [{ ...row, ...over }] }), true);
    expect("error" in out && out.error).toContain(says);
  });

  it("formats a price for the list", () => {
    expect(fmtPrice({ price_input: 0.3, price_cached_input: 0.006, price_output: 1.2 })).toBe(
      "$0.30 in · $0.006 cached · $1.20 out per 1M tokens",
    );
    expect(fmtPrice({ price_input: 0.3 })).toBe("");
  });
});

describe("off-peak pricing", () => {
  it("sends a window as a price factor and none when the discount is empty", () => {
    const out = providerBody(
      form({ offpeakPercent: "50", offpeakStart: "16:30", offpeakEnd: "00:30" }),
      true,
    );
    expect("body" in out && out.body.offpeak).toEqual({ start: "16:30", end: "00:30", factor: 0.5 });
    const none = providerBody(form({ offpeakStart: "16:30", offpeakEnd: "00:30" }), true);
    expect("body" in none && "offpeak" in none.body).toBe(false);
  });
  it("refuses a discount or window that does not fit", () => {
    for (const over of [
      { offpeakPercent: "100", offpeakStart: "16:30", offpeakEnd: "00:30" },
      { offpeakPercent: "0", offpeakStart: "16:30", offpeakEnd: "00:30" },
      { offpeakPercent: "half", offpeakStart: "16:30", offpeakEnd: "00:30" },
      { offpeakPercent: "50", offpeakStart: "24:00", offpeakEnd: "00:30" },
      { offpeakPercent: "50", offpeakStart: "16:30", offpeakEnd: "16:30" },
      { offpeakPercent: "50", offpeakStart: "", offpeakEnd: "00:30" },
    ]) {
      expect("error" in providerBody(form(over), true)).toBe(true);
    }
  });
  it("round-trips a stored window through the form and shows it", () => {
    const stored = {
      name: "deepseek",
      label: "",
      protocol: "openai-chat",
      base_url: "https://api.deepseek.com",
      models: [{ id: "deepseek-flash", context_window: 1048576 }],
      has_key: true,
      offpeak: { start: "16:30", end: "00:30", factor: 0.25 },
      created_at: "",
      updated_at: "",
    };
    const f = formOf(stored);
    expect([f.offpeakPercent, f.offpeakStart, f.offpeakEnd]).toEqual(["75", "16:30", "00:30"]);
    expect(fmtOffpeak(stored)).toBe("75% off 16:30–00:30 UTC");
    expect(fmtOffpeak({ offpeak: null })).toBe("");
  });
});
