import type { GlobalThemeOverrides } from 'naive-ui'

const APPLE_FONT = '-apple-system, BlinkMacSystemFont, "SF Pro Text", "SF Pro Display", "Inter", "Helvetica Neue", "PingFang SC", "Hiragino Sans GB", "Noto Sans SC", "Microsoft YaHei", sans-serif'

const sharedCommon = {
  primaryColor: '#0071e3',
  primaryColorHover: '#0077ed',
  primaryColorPressed: '#0066cc',
  primaryColorSuppl: '#0077ed',
  infoColor: '#0071e3',
  successColor: '#1a7f37',
  warningColor: '#9a6700',
  errorColor: '#c62828',
  borderRadius: '10px',
  borderRadiusSmall: '7px',
  fontFamily: APPLE_FONT,
  fontSize: '14px',
  fontWeightStrong: '600',
}

const POP_SHADOW = '0 12px 40px rgba(0, 0, 0, 0.12), 0 2px 6px rgba(0, 0, 0, 0.05)'
const POP_SHADOW_DARK = '0 12px 40px rgba(0, 0, 0, 0.55), 0 2px 6px rgba(0, 0, 0, 0.35)'

export const lightThemeOverrides: GlobalThemeOverrides = {
  common: {
    ...sharedCommon,
    bodyColor: '#f5f5f7',
    cardColor: '#ffffff',
    modalColor: '#ffffff',
    popoverColor: '#ffffff',
    tableColor: '#ffffff',
    inputColor: '#ffffff',
    borderColor: 'rgba(60, 60, 67, 0.12)',
    dividerColor: 'rgba(60, 60, 67, 0.09)',
    textColorBase: '#1d1d1f',
    textColor1: '#1d1d1f',
    textColor2: '#424245',
    textColor3: '#86868b',
    placeholderColor: '#86868b',
  },
  Card: {
    borderRadius: '16px',
    borderColor: 'rgba(0, 0, 0, 0.07)',
    boxShadow: '0 1px 2px rgba(0, 0, 0, 0.03), 0 6px 20px -14px rgba(0, 0, 0, 0.1)',
    paddingMedium: '20px',
    titleFontWeight: '600',
  },
  Button: {
    borderRadiusMedium: '10px',
    borderRadiusLarge: '12px',
    borderRadiusSmall: '8px',
    fontWeight: '500',
  },
  Input: {
    borderRadius: '10px',
    border: '1px solid rgba(60, 60, 67, 0.16)',
    borderHover: '1px solid rgba(60, 60, 67, 0.3)',
    borderFocus: '1px solid #0071e3',
    boxShadowFocus: '0 0 0 3px rgba(0, 113, 227, 0.14)',
    placeholderColor: '#86868b',
    paddingMedium: '8px 12px',
  },
  Select: {
    placeholderColor: '#86868b',
  },
  InternalSelection: {
    borderRadius: '10px',
    border: '1px solid rgba(60, 60, 67, 0.16)',
    borderHover: '1px solid rgba(60, 60, 67, 0.3)',
    borderActive: '1px solid #0071e3',
    borderFocus: '1px solid #0071e3',
    boxShadowActive: '0 0 0 3px rgba(0, 113, 227, 0.12)',
    boxShadowFocus: '0 0 0 3px rgba(0, 113, 227, 0.14)',
    placeholderColor: '#86868b',
  },
  Popover: {
    borderRadius: '14px',
    padding: '10px',
    boxShadow: POP_SHADOW,
  },
  Dropdown: {
    borderRadius: '12px',
    optionHeightMedium: '34px',
    padding: '6px',
    boxShadow: POP_SHADOW,
    optionColorHover: 'rgba(0, 0, 0, 0.045)',
    optionTextColorActive: '#1d1d1f',
  },
  Menu: {
    borderRadius: '10px',
    itemHeightMedium: '34px',
    itemBorderRadius: '10px',
  },
  Modal: {
    borderRadius: '20px',
    boxShadow: '0 24px 60px rgba(0, 0, 0, 0.18), 0 2px 8px rgba(0, 0, 0, 0.06)',
  },
  Dialog: {
    borderRadius: '20px',
    padding: '24px',
    iconSize: '32px',
    titleFontSize: '17px',
    titleFontWeight: '600',
  },
  Message: {
    borderRadius: '12px',
    padding: '11px 18px',
    boxShadow: '0 10px 30px rgba(0, 0, 0, 0.12), 0 2px 6px rgba(0, 0, 0, 0.05)',
  },
  Tag: {
    borderRadius: '6px',
  },
  Tooltip: {
    borderRadius: '8px',
    padding: '6px 10px',
    color: 'rgba(29, 29, 31, 0.94)',
    textColor: '#ffffff',
  },
  Popconfirm: {
    fontSize: '13.5px',
    iconSize: '18px',
  },
  DataTable: {
    borderRadius: '12px',
    borderColor: 'rgba(60, 60, 67, 0.09)',
    thColor: '#fafafa',
    thTextColor: '#6e6e73',
    thFontWeight: '600',
    tdColorHover: 'rgba(0, 0, 0, 0.022)',
    thPaddingMedium: '10px 12px',
    tdPaddingMedium: '11px 12px',
  },
}

export const darkThemeOverrides: GlobalThemeOverrides = {
  common: {
    ...sharedCommon,
    primaryColor: '#2997ff',
    primaryColorHover: '#64b5ff',
    primaryColorPressed: '#0071e3',
    primaryColorSuppl: '#0071e3',
    infoColor: '#2997ff',
    successColor: '#34d399',
    warningColor: '#fbbf24',
    errorColor: '#f87171',
    bodyColor: '#000000',
    cardColor: '#1c1c1e',
    modalColor: '#1c1c1e',
    popoverColor: '#2c2c2e',
    tableColor: '#1c1c1e',
    inputColor: '#1c1c1e',
    borderColor: 'rgba(255, 255, 255, 0.1)',
    dividerColor: 'rgba(255, 255, 255, 0.08)',
    textColorBase: '#f5f5f7',
    textColor1: '#f5f5f7',
    textColor2: '#d1d1d6',
    textColor3: '#98989d',
    placeholderColor: '#8e8e93',
  },
  Card: {
    borderColor: 'rgba(255, 255, 255, 0.08)',
    boxShadow: '0 1px 3px rgba(0, 0, 0, 0.3), 0 1px 2px rgba(0, 0, 0, 0.2)',
  },
  Input: {
    color: 'rgba(255, 255, 255, 0.04)',
    border: '1px solid rgba(255, 255, 255, 0.1)',
    borderHover: '1px solid rgba(255, 255, 255, 0.18)',
    borderFocus: '1px solid #2997ff',
    textColor: '#f5f5f7',
    placeholderColor: 'rgba(235, 235, 245, 0.6)',
    borderRadius: '10px',
    boxShadowFocus: '0 0 0 3px rgba(41, 151, 255, 0.2)',
  },
  Select: {
    placeholderColor: 'rgba(235, 235, 245, 0.6)',
  },
  InternalSelection: {
    borderRadius: '10px',
    border: '1px solid rgba(255, 255, 255, 0.1)',
    borderHover: '1px solid rgba(255, 255, 255, 0.18)',
    borderActive: '1px solid #2997ff',
    borderFocus: '1px solid #2997ff',
    boxShadowActive: '0 0 0 3px rgba(41, 151, 255, 0.18)',
    boxShadowFocus: '0 0 0 3px rgba(41, 151, 255, 0.2)',
    placeholderColor: 'rgba(235, 235, 245, 0.6)',
  },
  Popover: {
    boxShadow: POP_SHADOW_DARK,
  },
  Dropdown: {
    boxShadow: POP_SHADOW_DARK,
    optionColorHover: 'rgba(255, 255, 255, 0.07)',
    optionTextColorActive: '#f5f5f7',
  },
  Modal: {
    boxShadow: '0 24px 60px rgba(0, 0, 0, 0.6)',
  },
  Message: {
    boxShadow: '0 10px 30px rgba(0, 0, 0, 0.45)',
  },
  Tooltip: {
    color: 'rgba(245, 245, 247, 0.95)',
    textColor: '#1d1d1f',
  },
  DataTable: {
    borderColor: 'rgba(255, 255, 255, 0.08)',
    thColor: '#222224',
    thTextColor: '#98989d',
    tdColorHover: 'rgba(255, 255, 255, 0.04)',
  },
}
