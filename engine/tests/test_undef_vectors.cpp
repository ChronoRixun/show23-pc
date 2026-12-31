// A register that only one way into a join has written: the other way needs an undefined value of the same type.
// Seen in Show 23 on AMD with an F32x3 (native cube face lookup): "Unknown virtual reg type F32x3".
#include <cstdio>
#include "shader_recompiler/info.h"
#include "shader_recompiler/ir/ir_emitter.h"
#include "shader_recompiler/ir/passes/ir_passes.h"
#include "shader_recompiler/ir/program.h"

using namespace Shader;

template <typename Make>
static bool Joins(IR::Type type, IR::Opcode undefined, Make&& make) {
    Info info{};
    Common::ObjectPool<IR::Inst> pool;
    IR::Block entry(pool), left(pool), merge(pool);
    entry.AddBranch(&left);
    entry.AddBranch(&merge);
    left.AddBranch(&merge);
    IR::IREmitter left_ir(left), merge_ir(merge);
    const IR::VirtualReg reg{0, type};
    const auto in = [&](u32 n) { return left_ir.GetAttribute(IR::Attribute::Param0, n); };
    left_ir.SetVirtualReg(reg, make(left_ir, in));
    merge_ir.SetVectorReg(IR::VectorReg::V0, merge_ir.BitCast<IR::U32>(IR::F32{
                                                 merge_ir.CompositeExtract(merge_ir.GetVirtualReg(reg), 0)}));
    IR::Program program(info);
    program.blocks = {&entry, &left, &merge};
    program.post_order_blocks = {&merge, &left, &entry};
    Optimization::SsaRewritePass(program);
    for (IR::Inst& inst : entry.Instructions()) {
        if (inst.GetOpcode() == undefined && inst.Type() == type) {
            for (IR::Inst& phi : merge.Instructions()) {
                if (phi.GetOpcode() == IR::Opcode::Phi && phi.Type() == type && phi.NumArgs() == 2) {
                    return true;
                }
            }
        }
    }
    return false;
}

int main() {
    const bool two = Joins(IR::Type::F32x2, IR::Opcode::UndefF32x2, [](IR::IREmitter& ir, auto in) {
        return ir.CompositeConstruct(in(0), in(1));
    });
    const bool three = Joins(IR::Type::F32x3, IR::Opcode::UndefF32x3, [](IR::IREmitter& ir, auto in) {
        return ir.CompositeConstruct(in(0), in(1), in(2));
    });
    const bool four = Joins(IR::Type::F32x4, IR::Opcode::UndefF32x4, [](IR::IREmitter& ir, auto in) {
        return ir.CompositeConstruct(in(0), in(1), in(2), in(3));
    });
    std::printf("F32x2: %s, F32x3: %s, F32x4: %s\n", two ? "PASS" : "FAIL", three ? "PASS" : "FAIL",
                four ? "PASS" : "FAIL");
    return two && three && four ? 0 : 1;
}
