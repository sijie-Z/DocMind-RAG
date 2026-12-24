import { defineConfig } from 'unocss'

/**
 * DocMind 视觉语言：干净的 Apple-like 浅色界面。
 * 只覆写 blue 色阶为单一克制的动作蓝（#0071e3 系），其余沿用 UnoCSS 默认主题；
 * 所有色值均落在蓝—中性区间（check:no-purple 硬约束）。
 */
export default defineConfig({
  theme: {
    colors: {
      blue: {
        50: '#eef6ff',
        100: '#d9ecff',
        200: '#b8dcff',
        300: '#8cc8ff',
        400: '#59adff',
        500: '#1f92ff',
        600: '#0071e3',
        700: '#0066cc',
        800: '#0055ad',
        900: '#0a4688',
        950: '#082e57',
      },
    },
  },
})
