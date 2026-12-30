// A startRoand test that fails partway must not leave latches closed: later tests in the worker would wait 10 s.
import { afterEach } from 'vitest'
import { _resetRoandFeatureReadinessForTests } from '../../../../src/main/runtime/rpc/startup/roand-readiness'

afterEach(() => {
  _resetRoandFeatureReadinessForTests()
})
