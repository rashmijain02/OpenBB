import workspaceConfig from "../third_party/workspace/terminalpro/vite.config.ts";

export default async function config(environment) {
  const base = await workspaceConfig(environment);
  return {
    ...base,
    server: {
      ...base.server,
      proxy: {
        ...base.server?.proxy,
        "/__siteping": { target: "http://127.0.0.1:1425", changeOrigin: false },
      },
    },
    plugins: [...base.plugins, {
      name: "openbb-local-feedback",
      transformIndexHtml() {
        return [{
          tag: "script",
          attrs: { type: "module", src: "/__siteping/widget.js" },
          injectTo: "body",
        }];
      },
    }],
  };
}
