import { defineConfig, type Plugin } from 'vite';
import react from '@vitejs/plugin-react';
import { STAGE_MEDIA_CONFIG } from './src/config/stageMedia.ts';

function stagePosterPreloadPlugin(): Plugin {
  return {
    name: 'stage-poster-preload',
    transformIndexHtml(html) {
      const links: string[] = [];
      if (STAGE_MEDIA_CONFIG.desktop.posterUrl) {
        links.push(
          `    <link rel="preload" as="image" href="${STAGE_MEDIA_CONFIG.desktop.posterUrl}" media="(orientation: landscape)" fetchpriority="high" />`
        );
      }
      if (STAGE_MEDIA_CONFIG.mobile.posterUrl) {
        links.push(
          `    <link rel="preload" as="image" href="${STAGE_MEDIA_CONFIG.mobile.posterUrl}" media="(orientation: portrait)" fetchpriority="high" />`
        );
      }
      if (!links.length) return html;
      return html.replace('</head>', `${links.join('\n')}\n  </head>`);
    },
  };
}

export default defineConfig({
  plugins: [react(), stagePosterPreloadPlugin()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:8713',
      '/media': 'http://127.0.0.1:8713',
      '/healthz': 'http://127.0.0.1:8713',
      '/readyz': 'http://127.0.0.1:8713',
    },
  },
});
