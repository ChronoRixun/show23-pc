// SPDX-License-Identifier: GPL-2.0-or-later
#include <cassert>
#include <cstdio>
#include <cstdlib>
#include "common/hash.h"
#include "common/serdes.h"
#include "core/show23_gfx.h"
#include "shader_recompiler/ir/ir_emitter.h"
#include "shader_recompiler/ir/passes/ir_passes.h"
#include "shader_recompiler/profile.h"
#include "video_core/renderer_vulkan/vk_pipeline_serialization.h"

namespace {
using namespace Shader;
using IR::Opcode;
constexpr u32 GroupBytes = 1536 * 16;

// Evaluate the actual address expression emitted by the pass, with a variable LDS byte offset.
u32 Evaluate(IR::Value value, u32 group, u32 offset) {
    if (value.IsImmediate()) {
        return value.U32();
    }
    const auto& inst = *value.Inst();
    const auto arg = [&](size_t i) { return Evaluate(inst.Arg(i), group, offset); };
    switch (inst.GetOpcode()) {
    case Opcode::GetAttributeU32:
        if (inst.Arg(0).Attribute() == IR::Attribute::WorkgroupIndex) {
            return group;
        }
        assert(inst.Arg(0).Attribute() == IR::Attribute::LocalInvocationIndex);
        return offset;
    case Opcode::IMul32:
        return arg(0) * arg(1);
    case Opcode::IAdd32:
        return arg(0) + arg(1);
    case Opcode::ShiftRightLogical32:
        return arg(0) >> arg(1);
    default:
        std::abort();
    }
}

// Feed sealed, synthetic metadata to the production reader without opening a cache.
Vulkan::MetaState ReadVersion(const Info& info, u32 version) {
    const u64 hash = HashCombine(info.pgm_hash, u64{0});
    Serialization::Archive ar;
    Serialization::Writer header{ar};
    header.Write(u32{8}); // Shader metadata format
    header.Write(version);
    header.Write(hash ^ CacheCheck::SealedMark);
    header.Write(size_t{0});
    StageSpecialization spec{};
    spec.runtime_info.Initialize(info.hw_stage, info.sw_stage);
    spec.Serialize(ar);
    info.Serialize(ar);
    auto blob = ar.TakeOff();
    CacheCheck::AddSeal(blob);

    Info loaded{};
    StageSpecialization decoded{};
    decoded.info = &loaded;
    std::optional<Gcn::FetchShaderData> fetch;
    size_t index{};
    CacheCheck::Sum binary{};
    return Vulkan::LoadShaderMeta(std::move(blob), hash, loaded, fetch, decoded, index, binary);
}

void Check(bool probe, bool oversized) {
    Info info{};
    info.hw_stage = HwStage::Compute;
    info.sw_stage = SwStage::Compute;
    info.pgm_hash = probe ? CubeProbeReductionHash : 1;
    RuntimeInfo runtime{};
    runtime.Initialize(info.hw_stage, info.sw_stage);
    runtime.hw.cs.workgroup_size = {16, 16, 6};
    runtime.hw.cs.indirect = false;
    runtime.hw.cs.shared_memory_size = GroupBytes;
    Profile profile{};
    profile.max_shared_memory_size = oversized ? 16384 : 32768;
    profile.supports_workgroup_explicit_memory_layout = true;

    Common::ObjectPool<IR::Inst> pool;
    IR::Block block(pool);
    IR::Program program(info);
    program.blocks.push_back(&block);
    IR::IREmitter ir(block);
    const auto offset = ir.GetAttributeU32(IR::Attribute::LocalInvocationIndex);
    for (int bits : {16, 32, 64}) {
        ir.WriteShared(bits, ir.LoadShared(bits, false, offset), offset);
    }
    (void)ir.SharedAtomicIAdd(offset, ir.Imm32(1u), false);
    (void)ir.SharedAtomicIAdd(offset, ir.Imm64(u64{1}), false);
    Optimization::SharedMemoryToStoragePass(program, runtime, profile);
    const u32 plain = 16u | (probe ? 0x80000000u : 0u);
    const u32 shared = plain | Show23Gfx::CacheSharedIndexFlag;
    if (!probe && !oversized) {
        assert(info.buffers.empty());
        assert(ReadVersion(info, plain) == Vulkan::MetaState::Usable); // every other cached shader stays
        assert(ReadVersion(info, shared) == Vulkan::MetaState::Other);
        return;
    }
    assert(info.buffers.size() == 1 && info.buffers[0].buffer_type == BufferType::SharedMemory);
    assert(ReadVersion(info, shared) == Vulkan::MetaState::Usable);
    assert(ReadVersion(info, plain) == Vulkan::MetaState::Other); // cached before the repair
    const auto check_access = [&](Opcode opcode, u32 bytes) {
        unsigned found = 0;
        for (const auto& inst : block.Instructions()) {
            if (inst.GetOpcode() != opcode) {
                continue;
            }
            ++found;
            const auto index = inst.Arg(1);
            for (u32 group : {0u, 1u}) {
                for (u32 local = 0; local < GroupBytes; local += bytes) {
                    const u32 absolute = group * GroupBytes + local;
                    assert(Evaluate(index, group, local) == absolute / bytes);
                }
            }
            if (opcode == Opcode::StoreBufferU64 || opcode == Opcode::LoadBufferU64) {
                u32 fit = 0;
                for (u32 i = 0; i < 1536; ++i) {
                    fit += Evaluate(index, 0, i * 16 + 8) < GroupBytes / 8;
                }
                assert(fit == 1536);
            }
        }
        assert(found == 1);
    };
    check_access(Opcode::LoadBufferU16, 2);
    check_access(Opcode::StoreBufferU16, 2);
    check_access(Opcode::LoadBufferU32, 4);
    check_access(Opcode::StoreBufferU32, 4);
    check_access(Opcode::BufferAtomicIAdd32, 4);
    check_access(Opcode::LoadBufferU64, 8);
    check_access(Opcode::StoreBufferU64, 8);
    check_access(Opcode::BufferAtomicIAdd64, 8);
}
} // namespace

int main() {
#ifdef _WIN32
    _set_error_mode(_OUT_TO_STDERR); // a failed assert goes to the log, not into a window
#endif
    Show23Gfx::Configure("CUSA35521");
    Check(true, false);
    Check(false, true);
    Check(false, false);
    std::puts("Shared memory in a buffer: every access by value, all 1536 directions, old cache entries rejected");
}
