// HWF Studio 入口（DSH 客户端插件）
// 入口放在左侧栏「自动化任务」旁边；点进去在主区域显示 HWF 完整界面。
if (typeof window !== 'undefined' && window.__ModuleLoader__) {
  window.__ModuleLoader__.load({
    id: 'dsh-hwforge',
    factory(require) {
      const React = require('react')
      const h = React.createElement

      // 桌面版 DSH 页面是 dsh-app:// 协议，location.hostname 是 'dsh-app'，
      // 不能直接拼进 URL；只有 http(s) 访问时才跟随主机名（局域网场景）。
      function studioHost() {
        const host = location.hostname || ''
        if (location.protocol === 'http:' || location.protocol === 'https:') {
          if (host && host !== 'localhost' && /^[a-z0-9.-]+$/i.test(host)) return host
        }
        return '127.0.0.1'
      }
      const URL = `http://${studioHost()}:8766/`
      const PANEL_ID = 'hwf-studio'

      // 侧栏图标：圆角方块 + 芯片 + 走线，主题色描边
      function HwfIcon(props) {
        const size = (props && props.size) || 18
        return h('svg', {
          width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
          stroke: 'currentColor', strokeWidth: 1.6, strokeLinecap: 'round', strokeLinejoin: 'round',
        },
          h('rect', { x: 2.5, y: 2.5, width: 19, height: 19, rx: 5, strokeOpacity: 0.9 }),
          h('rect', { x: 8, y: 8, width: 8, height: 8, rx: 1.6 }),
          h('path', { d: 'M12 8V4.2 M12 16v3.8 M8 12H4.2 M16 12h3.8' }),
          h('circle', { cx: 18.2, cy: 5.8, r: 1.1, fill: 'currentColor', stroke: 'none' }),
        )
      }

      function HwfPanel() {
        return h('div', { style: { display: 'flex', flexDirection: 'column', height: '100%', minHeight: 0 } },
          h('iframe', {
            src: URL,
            style: { flex: 1, border: 0, width: '100%', minHeight: 0, background: '#14161a' },
            title: 'HWF Studio',
          }),
        )
      }

      return {
        inject: ['slots'],
        apply(ctx) {
          // 主区域页面
          try {
            ctx.slots.inject('main', () => ctx.slots.register({
              name: 'main', key: PANEL_ID,
            }, HwfPanel))
          } catch (error) { console.warn('[hwf] main slot unavailable', error) }
          // 左侧栏入口（与插件市场 / 自动化任务同一列）
          try {
            ctx.slots.inject('sidebar.panellist', () => ctx.slots.register({
              name: 'sidebar.panellist', id: PANEL_ID, order: 12,
              label: () => '硬件工坊',
            }, HwfIcon))
          } catch (error) { console.warn('[hwf] sidebar.panellist slot unavailable', error) }
        },
      }
    },
  })
}
