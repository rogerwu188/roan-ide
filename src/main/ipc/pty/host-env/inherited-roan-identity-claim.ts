// Imported first by roand's entries (esbuild runs it first); the built Electron main and daemon drop
// the same keys from their banner (config/build-plugins/inherited-roan-identity-banner.ts).
import { dropInheritedRoanIdentityEnv } from './inherited-roan-identity-env'

dropInheritedRoanIdentityEnv()
