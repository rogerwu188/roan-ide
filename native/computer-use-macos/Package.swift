// swift-tools-version: 6.0

import PackageDescription

let package = Package(
    name: "RoanComputerUseMacOS",
    platforms: [
        // Keep equal to MACOS_DEPLOYMENT_TARGET, the helper's LSMinimumSystemVersion (#20418).
        .macOS("13.4")
    ],
    products: [
        .library(
            name: "RoanComputerUseMacOSCore",
            targets: ["RoanComputerUseMacOSCore"]
        ),
        .executable(
            name: "roan-computer-use-macos",
            targets: ["RoanComputerUseMacOS"]
        )
    ],
    targets: [
        .target(
            name: "RoanComputerUseMacOSCore",
            path: "Sources/RoanComputerUseMacOSCore"
        ),
        .executableTarget(
            name: "RoanComputerUseMacOS",
            dependencies: ["RoanComputerUseMacOSCore"],
            path: "Sources/RoanComputerUseMacOS"
        ),
        .testTarget(
            name: "RoanComputerUseMacOSTests",
            dependencies: ["RoanComputerUseMacOSCore"],
            path: "Tests/RoanComputerUseMacOSTests"
        )
    ]
)
