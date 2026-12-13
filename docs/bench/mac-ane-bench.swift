import CoreML
import CoreMLLLM
import Foundation
import Tokenizers

@main
struct HOSANEBench {
    struct Prompt: Decodable {
        let id: String
        let prompt: String
    }

    struct Failure: Error {
        let detail: String
    }

    static let clock = ContinuousClock()
    static let outputCap = 48
    static let eos: Set<Int32> = [248044, 248045, 248046]

    static func main() async {
        do {
            try await run()
        } catch {
            FileHandle.standardError.write(Data("Mac ANE benchmark failed: \(error)\n".utf8))
            exit(1)
        }
    }

    static func elapsed(_ start: ContinuousClock.Instant) -> Double {
        let parts = (clock.now - start).components
        return Double(parts.seconds) * 1000 + Double(parts.attoseconds) / 1e15
    }

    static func report(_ prefix: String, _ fields: [String: Any]) throws {
        let data = try JSONSerialization.data(withJSONObject: fields, options: [.sortedKeys])
        FileHandle.standardOutput.write(Data("\(prefix) \(String(decoding: data, as: UTF8.self))\n".utf8))
    }

    static func run() async throws {
        guard CommandLine.arguments.count == 3 else {
            throw Failure(detail: "Expected verified model and tokenizer directories")
        }
        let modelRoot = URL(fileURLWithPath: CommandLine.arguments[1], isDirectory: true)
        let tokenizerRoot = URL(fileURLWithPath: CommandLine.arguments[2], isDirectory: true)
        let promptsPath = modelRoot.deletingLastPathComponent().appendingPathComponent("prompts.json")
        let prompts = try JSONDecoder().decode([Prompt].self, from: Data(contentsOf: promptsPath))
        guard prompts.count == 6, Set(prompts.map(\.id)).count == prompts.count else {
            throw Failure(detail: "Expected one six-turn batch")
        }

        let mlkv = modelRoot.appendingPathComponent("qwen3_5_0_8b_decode_chunks_mlkv", isDirectory: true)
        let isMLKV = FileManager.default.fileExists(atPath: mlkv.path)
        let packageRoot = isMLKV ? mlkv : modelRoot.appendingPathComponent("qwen3_5_2b_decode_chunks", isDirectory: true)
        let start = clock.now
        for chunk in ["chunk_a", "chunk_b", "chunk_c", "chunk_d"] {
            let source = packageRoot.appendingPathComponent("\(chunk).mlpackage")
            let destination = packageRoot.appendingPathComponent("\(chunk).mlmodelc")
            guard !FileManager.default.fileExists(atPath: destination.path) else {
                throw Failure(detail: "Expected fresh pinned packages")
            }
            let compiled = try await MLModel.compileModel(at: source)
            try FileManager.default.moveItem(at: compiled, to: destination)
        }
        let compileMS = elapsed(start)
        let tokenizer = try await AutoTokenizer.from(modelFolder: tokenizerRoot)
        let load = clock.now
        if isMLKV {
            let generator = Qwen35MLKVGenerator(cfg: .default0_8B)
            generator.setModelFolder(modelRoot)
            try await generator.load()
            try report("HOS_ANE_LOAD", ["compile_ms": compileMS, "load_ms": elapsed(load)])
            try await measure(prompts, tokenizer: tokenizer) { ids, token in
                let result = try await generator.generate(inputIds: ids, maxNewTokens: outputCap,
                                                          temperature: 0, topK: 1, topP: 1,
                                                          repetitionPenalty: 1, eosTokenIds: eos, onToken: token)
                return (result, generator.prefillMs, generator.decodeMsAvg)
            }
        } else {
            let generator = Qwen35Generator()
            generator.modelFolderOverride = modelRoot
            generator.setComputeUnits(prefill: .cpuAndNeuralEngine, decode: .cpuAndNeuralEngine)
            try generator.load()
            try report("HOS_ANE_LOAD", ["compile_ms": compileMS, "load_ms": elapsed(load)])
            try await measure(prompts, tokenizer: tokenizer) { ids, token in
                let result = try await generator.generate(inputIds: ids, maxNewTokens: outputCap,
                                                          temperature: 0, topK: 1, repetitionPenalty: 1,
                                                          eosTokenIds: eos, onToken: token)
                return (result, generator.prefillMs, generator.decodeMsAvg)
            }
        }
    }

    static func measure(
        _ prompts: [Prompt],
        tokenizer: any Tokenizer,
        generate: ([Int32], @escaping (Int32) -> Void) async throws -> ([Int32], Double, Double)
    ) async throws {
        for prompt in prompts {
            let messages: [Message] = [["role": "user", "content": prompt.prompt]]
            let input = try tokenizer.applyChatTemplate(messages: messages, tools: nil,
                                                         additionalContext: ["enable_thinking": false]).map(Int32.init)
            guard !input.isEmpty, input.count + outputCap <= 2048 else {
                throw Failure(detail: "Prompt exceeded the compiled context")
            }
            let start = clock.now
            var firstMS: Double?
            let (output, prefill, decode) = try await generate(input) { _ in
                if firstMS == nil { firstMS = elapsed(start) }
            }
            guard let firstMS, !output.isEmpty, output.count <= outputCap,
                  output.allSatisfy({ (0..<248320).contains($0) }) else {
                throw Failure(detail: "Native generation did not return valid tokens")
            }
            try report("HOS_ANE_TURN", [
                "id": prompt.id,
                "ttft_ms": firstMS,
                "elapsed_ms": elapsed(start),
                "prefill_ms": prefill,
                "decode_ms_avg": decode,
                "prompt_tokens": input.count,
                "generated_tokens": output.count,
                "eos": eos.contains(output.last!),
                "answer": tokenizer.decode(tokens: output.map(Int.init), skipSpecialTokens: true),
            ])
        }
    }
}
