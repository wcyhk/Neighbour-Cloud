import type { VRM } from '@pixiv/three-vrm'
import type { Mesh, Object3D, PerspectiveCamera } from 'three'

import { Box3, Euler, Quaternion, Vector3 } from 'three'

import { fullBodyLedFraming, isAdaptiveResident, isLedExhibitionViewport, residentDisplayMagnification, upperBodyFraming } from './resident-display.js'
import { readResidentGaze } from './resident-gaze-state.js'
import { bodyGestureOffsets, continuousWelcomeBody, createResidentMotionDirector, gestureOffsets, isFriendlyResidentMode, mascotFaceOffsets, residentAmbientOffsets } from './resident-gestures.js'

const bones = ['head', 'chest', 'spine', 'leftShoulder', 'rightShoulder', 'leftUpperArm', 'rightUpperArm', 'leftLowerArm', 'rightLowerArm', 'leftHand', 'rightHand'] as const
type GestureBone = typeof bones[number]
const zero = [0, 0, 0]
const unmanagedCameraViews = new WeakMap<PerspectiveCamera, PerspectiveCamera['view']>()

function vrmFramingBounds(vrm: VRM, exhibition: boolean): Box3 {
  const box = new Box3()
  const childBox = new Box3()
  vrm.scene.traverse((obj) => {
    if (!obj.visible)
      return
    const mesh = obj as Mesh
    if (!mesh.isMesh || !mesh.geometry || mesh.name.startsWith('VRMC_springBone_collider'))
      return
    if (!mesh.geometry.boundingBox)
      mesh.geometry.computeBoundingBox()
    if (!mesh.geometry.boundingBox)
      return
    childBox.copy(mesh.geometry.boundingBox)
    childBox.applyMatrix4(mesh.matrixWorld)
    box.union(childBox)
  })
  if (box.isEmpty())
    return box
  const height = box.max.y - box.min.y
  if (!exhibition || !vrm.humanoid || !Number.isFinite(height) || height <= 0)
    return box
  const anchor = vrm.humanoid.getRawBoneNode?.('hips')
    ?? vrm.humanoid.getRawBoneNode?.('spine')
    ?? vrm.humanoid.getRawBoneNode?.('head')
  const bonePos = anchor ? anchor.getWorldPosition(new Vector3()) : undefined
  const centerX = bonePos && Number.isFinite(bonePos.x) ? bonePos.x : (box.min.x + box.max.x) / 2
  const centerZ = bonePos && Number.isFinite(bonePos.z) ? bonePos.z : (box.min.z + box.max.z) / 2
  const halfX = Math.min((box.max.x - box.min.x) / 2, height * 0.18)
  const halfZ = Math.min((box.max.z - box.min.z) / 2, height * 0.12)
  box.min.x = centerX - halfX
  box.max.x = centerX + halfX
  box.min.z = centerZ - halfZ
  box.max.z = centerZ + halfZ
  return box
}

/** Fit the projection only: changing model scale disturbs VRM spring physics. */
export function residentVrmDisplay() {
  let fitted: { vrm: VRM, camera: PerspectiveCamera, beforeView: PerspectiveCamera['view'], afterView: string, cameraPosition: Vector3, cameraRotation: Quaternion, aspect: number, zoom: number, fov: number, width: number, height: number, exhibition: boolean } | undefined
  function restore() {
    if (fitted) {
      const original = unmanagedCameraViews.has(fitted.camera) ? unmanagedCameraViews.get(fitted.camera) : fitted.beforeView
      if (unmanagedCameraViews.has(fitted.camera) || JSON.stringify(fitted.camera.view) === fitted.afterView) {
        fitted.camera.view = original ? { ...original } : null
        fitted.camera.updateProjectionMatrix()
      }
      unmanagedCameraViews.delete(fitted.camera)
    }
    fitted = undefined
  }
  function update(vrm: VRM, camera?: PerspectiveCamera) {
    if (!camera)
      return
    const exhibition = isLedExhibitionViewport()
    if (!isAdaptiveResident() && !exhibition) {
      restore()
      return
    }
    if (!Number.isFinite(camera.aspect) || camera.aspect <= 0
      || !Number.isFinite(globalThis.innerWidth) || globalThis.innerWidth <= 0
      || !Number.isFinite(globalThis.innerHeight) || globalThis.innerHeight <= 0) {
      return
    }
    if (fitted?.vrm === vrm && fitted.camera === camera && JSON.stringify(camera.view) === fitted.afterView
      && camera.position.equals(fitted.cameraPosition) && camera.quaternion.equals(fitted.cameraRotation)
      && camera.aspect === fitted.aspect && camera.zoom === fitted.zoom && camera.fov === fitted.fov
      && globalThis.innerWidth === fitted.width && globalThis.innerHeight === fitted.height
      && fitted.exhibition === exhibition) {
      return
    }
    restore()
    if (unmanagedCameraViews.has(camera)) {
      const original = unmanagedCameraViews.get(camera)
      camera.view = original ? { ...original } : null
      camera.updateProjectionMatrix()
      unmanagedCameraViews.delete(camera)
    }
    vrm.scene.updateMatrixWorld(true)
    camera.updateMatrixWorld(true)
    camera.updateProjectionMatrix()
    const box = vrmFramingBounds(vrm, exhibition)
    if (box.isEmpty())
      return
    const projected = new Box3()
    for (const x of [box.min.x, box.max.x]) {
      for (const y of [box.min.y, box.max.y]) {
        for (const z of [box.min.z, box.max.z])
          projected.expandByPoint(new Vector3(x, y, z).project(camera))
      }
    }
    const magnification = residentDisplayMagnification()
    const box2d = { left: projected.min.x, right: projected.max.x, top: -projected.max.y, bottom: -projected.min.y }
    const fit = exhibition
      ? fullBodyLedFraming(box2d, { width: 2, height: 2 })
      : upperBodyFraming(box2d, { width: 2, height: 2 }, magnification, undefined)
    if (!fit)
      return
    const ratio = fit.scale
    const center = new Vector3((1 - fit.x) / ratio, (fit.y - 1) / ratio, 0)
    if (!Number.isFinite(ratio) || ratio <= 0 || ratio > 100)
      return
    const beforeView = camera.view ? { ...camera.view } : null
    unmanagedCameraViews.set(camera, beforeView)
    const base = beforeView?.enabled ? beforeView : { fullWidth: globalThis.innerWidth, fullHeight: globalThis.innerWidth / camera.aspect, offsetX: 0, offsetY: 0, width: globalThis.innerWidth, height: globalThis.innerWidth / camera.aspect }
    const width = base.width / ratio
    const height = base.height / ratio
    const aspect = camera.aspect
    camera.setViewOffset(base.fullWidth, base.fullHeight, base.offsetX + (center.x + 1) * base.width / 2 - width / 2, base.offsetY + (1 - center.y) * base.height / 2 - height / 2, width, height)
    camera.aspect = aspect
    camera.updateProjectionMatrix()
    fitted = { vrm, camera, beforeView, afterView: JSON.stringify(camera.view), cameraPosition: camera.position.clone(), cameraRotation: camera.quaternion.clone(), aspect, zoom: camera.zoom, fov: camera.fov, width: globalThis.innerWidth, height: globalThis.innerHeight, exhibition }
  }
  return { update, restore }
}

export function residentVrmGesture() {
  const reduced = matchMedia('(prefers-reduced-motion: reduce)')
  const poses = new Map<Object3D, { before: Quaternion, after: Quaternion, offset: Vector3 }>()
  const delta = new Quaternion()
  const forearmTwist = new Quaternion()
  const forearmAxis = new Vector3(1, 0, 0)
  const euler = new Euler()
  let currentVrm: VRM | undefined
  let director = createResidentMotionDirector()
  let eyePose: { vrm: VRM, auto: boolean, yaw: number, pitch: number } | undefined
  const appliedExpressions = new Set<string>()
  const gazeOffset = new Vector3()
  function clearExpressions() {
    if (!currentVrm?.expressionManager || !appliedExpressions.size) {
      appliedExpressions.clear()
      return
    }
    for (const name of appliedExpressions)
      currentVrm.expressionManager.setValue(name, 0)
    appliedExpressions.clear()
  }
  function restore() {
    for (const [bone, pose] of poses) {
      if (bone.quaternion.equals(pose.after))
        bone.quaternion.copy(pose.before)
    }
    poses.clear()
    gazeOffset.set(0, 0, 0)
    clearExpressions()
    if (eyePose?.vrm.lookAt) {
      eyePose.vrm.lookAt.autoUpdate = eyePose.auto
      eyePose.vrm.lookAt.yaw = eyePose.yaw
      eyePose.vrm.lookAt.pitch = eyePose.pitch
    }
    eyePose = undefined
  }
  function update(vrm: VRM, deltaSeconds = 1 / 60) {
    if (currentVrm !== vrm) {
      restore()
      currentVrm = vrm
      director = createResidentMotionDirector()
    }
    if (document.hidden || reduced.matches) {
      restore()
      return
    }
    const gesture = Reflect.get(globalThis, '__NEIGHBOUR_RESIDENT_GESTURE__')
    const now = performance.now()
    const offsets = gestureOffsets(gesture, now)
    const gaze = readResidentGaze(now)
    const mascot = isFriendlyResidentMode()
    const plan = director.update(now, gesture, !!gaze, mascot)
    const welcome = document.body?.dataset?.cloudView === 'resident' ? continuousWelcomeBody(now, plan.kind === 'care', vrm.meta?.metaVersion, plan) : undefined
    const ambient = welcome ? residentAmbientOffsets(now, plan.kind, !!gaze, mascot, plan) : undefined
    const face = mascotFaceOffsets(now, plan.kind, mascot, plan)
    if (face && vrm.expressionManager) {
      const exprMap = vrm.expressionManager.expressionMap || {}
      const hasExpr = (name: string) => Boolean(exprMap[name])
      const next = new Map<string, number>()
      const smileName = hasExpr('happy') ? 'happy' : hasExpr('joy') ? 'joy' : ''
      if (smileName)
        next.set(smileName, face.smile)
      if (hasExpr('blinkLeft') && hasExpr('blinkRight')) {
        if (face.blinkLeft > 0.01)
          next.set('blinkLeft', face.blinkLeft)
        if (face.blinkRight > 0.01)
          next.set('blinkRight', face.blinkRight)
      }
      else if (hasExpr('blink')) {
        const blink = Math.max(face.blinkLeft, face.blinkRight)
        if (blink > 0.01)
          next.set('blink', blink)
      }
      for (const prev of [...appliedExpressions]) {
        if (!next.has(prev)) {
          vrm.expressionManager.setValue(prev, 0)
          appliedExpressions.delete(prev)
        }
      }
      for (const [name, value] of next) {
        vrm.expressionManager.setValue(name, value)
        appliedExpressions.add(name)
      }
    }
    else {
      clearExpressions()
    }
    const scan = gesture?.kind === 'idle' && gaze ? 0 : 1
    const dt = Number.isFinite(deltaSeconds) ? Math.max(0, Math.min(1 / 15, deltaSeconds)) : 1 / 60
    const blend = 1 - Math.exp(-9 * dt)
    gazeOffset.lerp(new Vector3(gaze ? -gaze.x * 20 : 0, gaze ? gaze.y * 12 : 0, 0), 1 - Math.exp(-(gaze ? 16 : 9) * dt))
    if (gaze && vrm.lookAt) {
      eyePose ||= { vrm, auto: vrm.lookAt.autoUpdate, yaw: vrm.lookAt.yaw, pitch: vrm.lookAt.pitch }
      vrm.lookAt.autoUpdate = false
      // Head may turn further; eyes stay inside the native gentle range.
      vrm.lookAt.yaw = Math.max(-12, Math.min(12, gazeOffset.x * 0.85))
      vrm.lookAt.pitch = Math.max(-8, Math.min(8, gazeOffset.y * 0.85))
    }
    else if (eyePose?.vrm.lookAt) {
      eyePose.vrm.lookAt.autoUpdate = eyePose.auto
      eyePose.vrm.lookAt.yaw = eyePose.yaw
      eyePose.vrm.lookAt.pitch = eyePose.pitch
      eyePose = undefined
    }
    if (!offsets && !poses.size && !gaze && !welcome)
      return
    const targets: Partial<Record<GestureBone, number[]>> = {
      ...bodyGestureOffsets(gesture, now),
      ...welcome,
      ...(offsets
        ? {
            head: [offsets.y * scan, offsets.x * scan, offsets.z],
            chest: [offsets.y * 0.18, offsets.x * 0.18, offsets.body * 0.18],
          }
        : {}),
    }
    if (ambient) {
      const head = targets.head || zero
      const chest = targets.chest || zero
      const spine = targets.spine || zero
      targets.head = [head[0] + ambient.y, head[1] + ambient.x, head[2] + ambient.z]
      targets.chest = [chest[0], chest[1] + ambient.body, chest[2] + ambient.body * 0.35]
      targets.spine = [spine[0] + ambient.body * 0.4, spine[1] + ambient.body * 0.5, spine[2]]
    }
    if (gaze || gazeOffset.lengthSq() > 1e-6) {
      const head = targets.head || zero
      targets.head = [head[0] + gazeOffset.y, head[1] + gazeOffset.x, head[2]]
    }
    // The native idle mixer runs first. Welcome arms use a normalized pose:
    // adding them to an authored arms-down pose folds palms off screen.
    // Head/body/gaze remain additive. Restore the untouched authored pose
    // when hidden or reduced-motion, without accumulating rotations.
    for (const name of bones) {
      const bone = vrm.humanoid.getNormalizedBoneNode(name)
      if (!bone)
        continue
      const old = poses.get(bone)
      if (old && bone.quaternion.equals(old.after))
        bone.quaternion.copy(old.before)
      const pose = old || { before: bone.quaternion.clone(), after: bone.quaternion.clone(), offset: new Vector3() }
      pose.before.copy(bone.quaternion)
      const target = targets[name] || zero
      const limit = name.endsWith('LowerArm') ? 150 : 75
      const clamp = (value: number) => Number.isFinite(value) ? Math.max(-limit, Math.min(limit, value)) : 0
      if (!old && welcome && /(?:UpperArm|LowerArm|Hand)$/.test(name))
        pose.offset.set(clamp(target[0]), clamp(target[1]), clamp(target[2]))
      pose.offset.x += (clamp(target[0]) - pose.offset.x) * blend
      pose.offset.y += (clamp(target[1]) - pose.offset.y) * blend
      pose.offset.z += (clamp(target[2]) - pose.offset.z) * blend
      if (!targets[name] && pose.offset.lengthSq() < 1e-8) {
        poses.delete(bone)
        continue
      }
      const rad = Math.PI / 180
      if (welcome && name.endsWith('LowerArm')) {
        // Bend the elbow, then roll around the bent forearm's own axis.
        // XYZ Euler would roll around the upper-arm axis and move the hand.
        delta.setFromEuler(euler.set(0, pose.offset.y * rad, pose.offset.z * rad))
        forearmTwist.setFromAxisAngle(forearmAxis, pose.offset.x * rad)
        delta.multiply(forearmTwist)
      }
      else {
        delta.setFromEuler(euler.set(pose.offset.x * rad, pose.offset.y * rad, pose.offset.z * rad))
      }
      if (welcome && /(?:UpperArm|LowerArm|Hand)$/.test(name))
        bone.quaternion.copy(delta)
      else
        bone.quaternion.multiply(delta)
      pose.after.copy(bone.quaternion)
      poses.set(bone, pose)
    }
  }
  return { update, restore }
}
