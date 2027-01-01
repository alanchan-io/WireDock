//
//  WireDockSensorBridge.swift
//  WireDock — 藍牙（BLE）非螢幕感測資料：iPhone 端
//
//  用法（貼進你正在調試的 iOS App，例如運動 App；記得保留強引用）：
//
//      import CoreMotion
//      final class AppDelegate ... { var sensorBridge: WireDockSensorBridge? }
//      // 例如在 ViewController.viewDidLoad 或你要開始測試時：
//      sensorBridge = WireDockSensorBridge()
//      sensorBridge?.start()
//
//  啟動後 iPhone 會以 BLE 廣播服務 7D7E0001-...，名稱為「WireDock」。
//  PC 端的 WireDock MCP（或任何 BLE 工具）連上後，用 CONTROL 特徵寫入：
//      {"type":"config","sensors":["gyro","accel","attitude","mag"],"rate_hz":50}
//  本檔案就只會開啟你選中的感測器，並經 DATA 特徵以 JSON 通知送出：
//      {"t":12345,"gyro":[x,y,z],"accel":[x,y,z],"attitude":[pitch,roll,yaw],"quat":[x,y,z,w],"mag":[x,y,z]}
//  單位：gyro rad/s；accel g（含重力）；attitude 度；mag µT（未校準）。
//
//  說明：
//  - 這是除錯/測試用途的公開 GATT 服務，沒有任何加密或配對要求；只在你要測試時 start()，
//    測完呼叫 stop()。資料只經 BLE 在近距離傳到你的電腦，不會上網。
//  - 螢幕影像與操作仍然必須用 USB 線（WireDock 的 serve-web 通道）；BLE 只負責這些非螢幕感測資料。
//  - iOS 沒有系統級的「藍牙感測器伺服器」，所以一定要由 App 內（例如正在被調試的 App）啟動本類別。
//

import Foundation
import CoreBluetooth
import CoreMotion
import UIKit

final class WireDockSensorBridge: NSObject, CBPeripheralManagerDelegate {

    static let serviceUUID = CBUUID(string: "7D7E0001-5764-6F63-6B00-000000000000")
    static let controlUUID = CBUUID(string: "7D7E0002-5764-6F63-6B00-000000000000")
    static let dataUUID    = CBUUID(string: "7D7E0003-5764-6F63-6B00-000000000000")
    static let infoUUID    = CBUUID(string: "7D7E0004-5764-6F63-6B00-000000000000")

    private var peripheral: CBPeripheralManager?
    private var dataChar: CBMutableCharacteristic?
    private var infoData: Data = Data("{}".utf8)

    private let motion = CMMotionManager()
    private var enabled: Set<String> = []
    private var rateHz: Double = 50
    private var startedAt = Date()
    private var running = false

    // MARK: - 對外 API

    /// 開始廣播（可重複呼叫，安全）。
    func start() {
        DispatchQueue.main.async {
            guard !self.running else { return }
            self.running = true
            self.startedAt = Date()
            self.infoData = self.makeInfoJSON()
            if self.peripheral == nil {
                self.peripheral = CBPeripheralManager(delegate: self, queue: nil)
            } else {
                self.setupService()
            }
        }
    }

    /// 停止廣播與所有感測器（測完請呼叫，避免耗電）。
    func stop() {
        DispatchQueue.main.async {
            self.running = false
            self.stopSensors()
            self.enabled = []
            if let p = self.peripheral {
                if p.isAdvertising { p.stopAdvertising() }
                p.removeAllServices()
            }
            self.dataChar = nil
            self.peripheral = nil
        }
    }

    // MARK: - 感測器

    private func stopSensors() {
        motion.stopGyroUpdates()
        motion.stopAccelerometerUpdates()
        motion.stopDeviceMotionUpdates()
        motion.stopMagnetometerUpdates()
    }

    private func apply(sensors: Set<String>, rate: Double) {
        stopSensors()
        enabled = sensors
        rateHz = rate
        let interval = 1.0 / max(1.0, min(200.0, rate))
        let queue = OperationQueue.main

        if sensors.contains("gyro"), motion.isGyroAvailable {
            motion.gyroUpdateInterval = interval
            motion.startGyroUpdates(to: queue) { [weak self] data, _ in
                guard let self = self, let d = data else { return }
                let w = d.rotationRate
                self.emit(["t": self.ms(), "gyro": [self.r(w.x), self.r(w.y), self.r(w.z)]])
            }
        }
        if sensors.contains("accel"), motion.isAccelerometerAvailable {
            motion.accelerometerUpdateInterval = interval
            motion.startAccelerometerUpdates(to: queue) { [weak self] data, _ in
                guard let self = self, let d = data else { return }
                let a = d.acceleration
                self.emit(["t": self.ms(), "accel": [self.r(a.x), self.r(a.y), self.r(a.z)]])
            }
        }
        if (sensors.contains("attitude") || sensors.contains("quat")), motion.isDeviceMotionAvailable {
            motion.deviceMotionUpdateInterval = interval
            motion.startDeviceMotionUpdates(using: .xArbitraryZVertical, to: queue) { [weak self] dm, _ in
                guard let self = self, let att = dm?.attitude else { return }
                let deg = 180.0 / Double.pi
                var msg: [String: Any] = [
                    "t": self.ms(),
                    "attitude": [self.r(att.pitch * deg), self.r(att.roll * deg), self.r(att.yaw * deg)],
                    "quat": [self.r3(att.quaternion.x), self.r3(att.quaternion.y),
                             self.r3(att.quaternion.z), self.r3(att.quaternion.w)],
                ]
                if sensors.contains("gyro") || sensors.contains("accel") { msg["t"] = self.ms() }
                self.emit(msg)
            }
        }
        if sensors.contains("mag"), motion.isMagnetometerAvailable {
            motion.magnetometerUpdateInterval = interval
            motion.startMagnetometerUpdates(to: queue) { [weak self] data, _ in
                guard let self = self, let d = data else { return }
                let m = d.magneticField
                self.emit(["t": self.ms(), "mag": [self.r(m.x), self.r(m.y), self.r(m.z)]])
            }
        }
    }

    private func ms() -> Int { Int(Date().timeIntervalSince(startedAt) * 1000) }
    private func r(_ v: Double) -> Double { (v * 10000).rounded() / 10000 }
    private func r3(_ v: Double) -> Double { (v * 1000).rounded() / 1000 }

    private func emit(_ dict: [String: Any]) {
        guard running, let p = peripheral, let ch = dataChar else { return }
        guard let data = try? JSONSerialization.data(withJSONObject: dict, options: []) else { return }
        // 通知不可超過目前 MTU-3；太大就丟掉這一筆（可調低 rate_hz 或關掉部分感測器）
        if data.count > p.maximumUpdateValueLength { return }
        _ = p.updateValue(data, for: ch, onSubscribedCentrals: nil)
    }

    // MARK: - GATT

    private func makeInfoJSON() -> Data {
        var sensors: [String] = []
        if motion.isGyroAvailable { sensors.append("gyro") }
        if motion.isAccelerometerAvailable { sensors.append("accel") }
        if motion.isDeviceMotionAvailable { sensors.append("attitude") }
        if motion.isMagnetometerAvailable { sensors.append("mag") }
        let info: [String: Any] = [
            "name": UIDevice.current.name,
            "fw": "wd-bridge-1",
            "sensors": sensors,
            "max_hz": 100,
        ]
        return (try? JSONSerialization.data(withJSONObject: info, options: [])) ?? Data("{}".utf8)
    }

    private func setupService() {
        guard let p = peripheral else { return }
        if p.isAdvertising { p.stopAdvertising() }
        p.removeAllServices()

        let control = CBMutableCharacteristic(type: Self.controlUUID,
                                              properties: [.write, .writeWithoutResponse],
                                              value: nil, permissions: [.writeable])
        let data = CBMutableCharacteristic(type: Self.dataUUID,
                                           properties: [.notify],
                                           value: nil, permissions: [])
        let info = CBMutableCharacteristic(type: Self.infoUUID,
                                           properties: [.read],
                                           value: infoData, permissions: [.readable])
        let service = CBMutableService(type: Self.serviceUUID, primary: true)
        service.characteristics = [control, data, info]
        self.dataChar = data
        p.add(service)
    }

    // MARK: - CBPeripheralManagerDelegate

    func peripheralManagerDidUpdateState(_ peripheral: CBPeripheralManager) {
        guard running else { return }
        if peripheral.state == .poweredOn {
            setupService()
        }
        // .poweredOff / .unauthorized：iPhone 藍牙關了或被拒；之後開啟時會再回調
    }

    func peripheralManager(_ peripheral: CBPeripheralManager, didAdd service: CBService, error: Error?) {
        guard running, error == nil else { return }
        peripheral.startAdvertising([
            CBAdvertisementDataServiceUUIDsKey: [Self.serviceUUID],
            CBAdvertisementDataLocalNameKey: "WireDock",
        ])
    }

    func peripheralManagerDidStartAdvertising(_ peripheral: CBPeripheralManager, error: Error?) {
        if let e = error { print("[WireDockSensorBridge] advertising error:", e.localizedDescription) }
    }

    func peripheralManager(_ peripheral: CBPeripheralManager,
                           didReceiveWrite requests: [CBATTRequest]) {
        if let req = requests.first, let v = req.value,
           let obj = (try? JSONSerialization.jsonObject(with: v, options: [])) as? [String: Any] {
            let type = (obj["type"] as? String) ?? ""
            if type == "config" {
                let names = Set(((obj["sensors"] as? [String]) ?? []).map { $0.lowercased() })
                let rate = (obj["rate_hz"] as? NSNumber)?.doubleValue ?? 50.0
                apply(sensors: names, rate: rate)
            }
            peripheral.respond(to: requests, withResult: .success)
        } else {
            peripheral.respond(to: requests, withResult: .invalidAttributeValueLength)
        }
    }
}
