import { describe, it, expect } from 'vitest'
import {
  NODE_CARD_HEIGHT,
  NODE_CARD_WIDTH,
  resolveNodeOverlaps,
} from '../utils/nodeLayout'

const overlaps = (a: { x: number; y: number }, b: { x: number; y: number }) =>
  Math.abs(a.x - b.x) < NODE_CARD_WIDTH && Math.abs(a.y - b.y) < NODE_CARD_HEIGHT

const pos = (node: { position?: { x?: unknown; y?: unknown } }) => ({
  x: Number(node.position?.x),
  y: Number(node.position?.y),
})

describe('workflow node layout', () => {
  it('模板重排：旧 200×100 间距变为无重叠的两列网格', () => {
    const nodes = [
      { id: 'input', position: { x: 50, y: 200 } },
      { id: 'search', position: { x: 200, y: 100 } },
      { id: 'llm_1', position: { x: 400, y: 100 } },
      { id: 'llm_2', position: { x: 600, y: 200 } },
      { id: 'output', position: { x: 800, y: 200 } },
    ]
    const laid = resolveNodeOverlaps(nodes, true)
    for (let i = 0; i < laid.length; i++) {
      for (let j = i + 1; j < laid.length; j++) {
        expect(overlaps(pos(laid[i]), pos(laid[j]))).toBe(false)
      }
    }
  })

  it('打开旧存档：仅重叠节点下移，未重叠节点保持原位置', () => {
    const nodes = [
      { id: 'a', position: { x: 100, y: 100 } },
      { id: 'b', position: { x: 120, y: 120 } },
      { id: 'c', position: { x: 1200, y: 900 } },
    ]
    const laid = resolveNodeOverlaps(nodes, false)
    expect(laid[0].position).toEqual({ x: 100, y: 100 })
    expect(overlaps(pos(laid[0]), pos(laid[1]))).toBe(false)
    expect(laid[2].position).toEqual({ x: 1200, y: 900 })
  })

  it('缺失/非法坐标回退到网格位置', () => {
    const laid = resolveNodeOverlaps(
      [
        { id: 'a', position: { x: Number.NaN, y: undefined } },
        { id: 'b' },
      ],
      true,
    )
    expect(laid[0].position).toEqual({ x: 80, y: 100 })
    expect(laid[1].position).toEqual({ x: 480, y: 100 })
  })
})
