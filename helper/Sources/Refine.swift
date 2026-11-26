import Foundation
import FoundationModels

// MARK: - refine: polish / structure a transcript with Apple's on-device model
//
//   freeflo-helper refine --check
//       -> {"available": true} or {"available": false, "reason": "..."}
//   freeflo-helper refine            (stdin: {"instructions", "text", "max_tokens"?})
//       -> {"ok": true, "text": "...", "elapsed_ms": 123}
//       -> {"ok": false, "code": "...", "message": "..."}   (exit 0; caller falls back)
//
// Everything runs on this Mac (SystemLanguageModel.default, the Apple
// Intelligence model). The prompt lives in Python (engine/apple_refiner.py)
// so the fidelity rules are in one place; this is only the transport.

private func emit(_ object: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: object, options: []),
       let line = String(data: data, encoding: .utf8) {
        print(line)
    }
}

private func unavailableReason(_ model: SystemLanguageModel) -> String? {
    switch model.availability {
    case .available:
        return nil
    case .unavailable(let reason):
        switch reason {
        case .deviceNotEligible: return "device_not_eligible"
        case .appleIntelligenceNotEnabled: return "apple_intelligence_off"
        case .modelNotReady: return "model_not_ready"
        @unknown default: return "unavailable"
        }
    @unknown default:
        return "unavailable"
    }
}

@MainActor
func refineCommand(_ args: [String]) async -> Int32 {
    let model = SystemLanguageModel.default
    let reason = unavailableReason(model)

    if args.contains("--check") {
        if let reason {
            emit(["available": false, "reason": reason])
        } else {
            emit(["available": true])
        }
        return 0
    }

    let input = FileHandle.standardInput.readDataToEndOfFile()
    guard let request = (try? JSONSerialization.jsonObject(with: input)) as? [String: Any],
          let text = request["text"] as? String,
          let instructions = request["instructions"] as? String else {
        emit(["ok": false, "code": "bad_request", "message": "expected {instructions, text} on stdin"])
        return 0
    }
    if let reason {
        emit(["ok": false, "code": reason, "message": "Apple Intelligence model unavailable"])
        return 0
    }
    let maxTokens = (request["max_tokens"] as? Int) ?? 1200

    let started = Date()
    do {
        let session = LanguageModelSession(model: model, instructions: instructions)
        // Low temperature: this is editing, not writing.
        let options = GenerationOptions(temperature: 0.1, maximumResponseTokens: maxTokens)
        let response = try await session.respond(to: text, options: options)
        let ms = Int(Date().timeIntervalSince(started) * 1000)
        emit(["ok": true, "text": response.content, "elapsed_ms": ms])
    } catch let error as LanguageModelSession.GenerationError {
        let code: String
        switch error {
        case .exceededContextWindowSize: code = "too_long"
        case .guardrailViolation: code = "guardrail"
        case .unsupportedLanguageOrLocale: code = "unsupported_language"
        default: code = "generation_failed"
        }
        emit(["ok": false, "code": code, "message": String(describing: error)])
    } catch {
        emit(["ok": false, "code": "generation_failed", "message": String(describing: error)])
    }
    return 0
}
