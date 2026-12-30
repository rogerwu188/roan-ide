@testable import RoanComputerUseMacOSCore
import XCTest

final class AgentPeerSigningPolicyTests: XCTestCase {
    func testReleaseSignedHelperRequiresItsOwnTeam() {
        XCTAssertEqual(
            AgentPeerSigningPolicy.requiredPeerTeamIdentifier(
                helperTeamIdentifier: "EXAMPLE123",
                helperHasHardenedRuntime: true
            ),
            "EXAMPLE123"
        )
    }

    func testDevHelperSignedWithALocalIdentityKeepsBundleIdMatching() {
        // Why: `pnpm dev` signs the helper with a local identity but runs an ad-hoc Electron peer.
        XCTAssertNil(
            AgentPeerSigningPolicy.requiredPeerTeamIdentifier(
                helperTeamIdentifier: "EXAMPLE123",
                helperHasHardenedRuntime: false
            )
        )
    }

    func testAdHocHelperKeepsBundleIdMatching() {
        XCTAssertNil(
            AgentPeerSigningPolicy.requiredPeerTeamIdentifier(
                helperTeamIdentifier: nil,
                helperHasHardenedRuntime: false
            )
        )
        XCTAssertNil(
            AgentPeerSigningPolicy.requiredPeerTeamIdentifier(
                helperTeamIdentifier: "",
                helperHasHardenedRuntime: true
            )
        )
    }
}
