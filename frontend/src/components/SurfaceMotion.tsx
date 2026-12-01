import { motion, useIsPresent, type HTMLMotionProps } from 'motion/react'
import { motionTiming, surfaceTransition, useLiveReducedMotion } from '../lib/motion'
import './SurfaceMotion.css'

/** 由调用处的 AnimatePresence 保留退场，避免关闭时提前释放模态顶层。 */
export function DialogSurface(props: HTMLMotionProps<'dialog'>) {
  const present = useIsPresent()
  const reduced = useLiveReducedMotion()
  return <motion.dialog {...props} data-dialog-surface="" data-exiting={!present || undefined}
    inert={!present} aria-hidden={!present || undefined} variants={surfaceTransition}
    initial={reduced ? false : 'initial'}
    animate={reduced ? { opacity: 1, y: 0, transition: { duration: 0 } } : 'enter'}
    exit={reduced ? { opacity: 0, transition: { duration: 0 } } : 'exit'} />
}

/** 轻量浮层与原位展开区域共用节奏，退出后不再接收交互。 */
export function Surface({ collapse = false, ...props }: HTMLMotionProps<'div'> & { collapse?: boolean }) {
  const present = useIsPresent()
  const reduced = useLiveReducedMotion()
  return <motion.div {...props} inert={!present} aria-hidden={!present || undefined}
    variants={surfaceTransition} initial={reduced ? false : collapse ? { height: 0, opacity: 0 } : 'initial'}
    animate={collapse ? { height: 'auto', opacity: 1, transition: { duration: reduced ? 0 : motionTiming.quick, ease: motionTiming.ease } } : reduced ? { opacity: 1, y: 0, transition: { duration: 0 } } : 'enter'}
    exit={collapse ? { height: 0, opacity: 0, transition: { duration: reduced ? 0 : motionTiming.quick, ease: motionTiming.ease } } : reduced ? { opacity: 0, transition: { duration: 0 } } : 'exit'}
    style={collapse ? { ...props.style, overflow: 'hidden' } : props.style} />
}
