"""Find lexical owners of fresh scalar host and device lists that cannot escape.

This analysis follows aliases and walks all AST fields. Unknown calls, stored
references, nested functions and shared-reference promotion are escapes. Only
function-scope fresh producers are selected. Direct calls are eligible only
when their resolved synchronous function has a structurally fresh return.
"""
from dataclasses import fields

from ..ast_nodes import (
    Node, Identifier, VarDecl, Assignment, Return, Call, Member, Literal,
    CopyExpr, BinOp, Lambda, FuncDecl, Ternary, Range, Block, Guard, ExprStmt, is_gpu_flat_policy,
)


def scoped_flat_owners(body, checker, parameters):
    aliases = {}
    assigned = {}
    candidates = set()
    escaping = set()
    reserved = set(parameters)
    scalar_types = {'I','I8','I16','I32','I64','U','U8','U16','U32','U64','R','R32','R64','B','L'}

    def flat(node):
        typ = checker.infer_type(node) if node is not None else None
        if typ is None or typ.has('+N') or typ.policy_of('+R') not in (None, 'Flat'):
            return False
        base = checker.resolve_alias(typ.base)
        return base.startswith('[') and base.endswith(']') and base[1:-1] in scalar_types

    def borrowed(node):
        while isinstance(node, Member):
            node = node.obj
        return isinstance(node, Identifier)

    def fresh_return(node, parameters):
        # Inspect the actual resolved body, never a name or return type alone.
        # A single literal/copy return is fresh on every normal exit. Calls,
        # arbitrary alias returns, captures and suspended functions are not
        # covered by this contract.
        if isinstance(node, Literal):
            return node.typ == 'list'
        if isinstance(node, Ternary):
            return fresh_return(node.then, parameters) and fresh_return(node.else_, parameters)
        if isinstance(node, CopyExpr):
            return (node.target_mod in ('', None, '+R(Flat)')
                    and isinstance(node.obj, Identifier) and node.obj.name in parameters)
        return False

    def fresh_call(node):
        if not isinstance(node.func, Identifier):
            return False
        sig = checker.call_resolution.get(id(node))
        if sig is None or sig.decl is None or sig.is_async or sig.owner_class or sig.parent_func:
            return False
        decl = sig.decl
        if decl.mods or decl.is_ai or decl.is_abstract or decl.is_compiletime or decl.type_params or sig.trailing:
            return False
        if not sig.ret or sig.ret.has('+N') or sig.ret.policy_of('+R') not in (None, 'Flat'):
            return False
        base = checker.resolve_alias(sig.ret.base)
        if not (base.startswith('[') and base.endswith(']') and base[1:-1] in scalar_types):
            return False
        if len(decl.body) != 1 or not isinstance(decl.body[0], Return):
            return False
        # Copy operands must be fixed-width list parameters, not scalar
        # values or overloaded class copy methods.
        parameters = set()
        for name, typ in sig.params:
            b = checker.resolve_alias(typ.base)
            if not typ.has('+N') and typ.policy_of('+R') in (None, 'Flat') and b.startswith('[') and b.endswith(']') and b[1:-1] in scalar_types:
                parameters.add(name)
        return fresh_return(decl.body[0].expr, parameters)

    def fresh(node):
        if isinstance(node, Literal):
            return node.typ == 'list'
        if isinstance(node, Ternary):
            return fresh(node.then) and fresh(node.else_)
        if isinstance(node, CopyExpr):
            return (node.target_mod in ('', None, '+R(Flat)') or is_gpu_flat_policy(node.target_mod[3:-1] if node.target_mod and node.target_mod.startswith('+R(') else None)) and borrowed(node.obj)
        if isinstance(node, BinOp) and node.op in ('+','-','*'):
            return flat(node) and all(borrowed(part) or isinstance(part,Literal) for part in (node.left,node.right))
        if isinstance(node, Call) and fresh_call(node):
            return True
        return (isinstance(node, Call) and isinstance(node.func, Member)
                and node.func.attr in ('take','drop','skip','slice') and borrowed(node.func.obj))

    for statement in body:
        name = statement.name if isinstance(statement,VarDecl) else (
            statement.lhs.name if isinstance(statement,Assignment) and isinstance(statement.lhs,Identifier) else None)
        init = statement.init if isinstance(statement,VarDecl) else (
            statement.rhs if isinstance(statement,Assignment) else None)
        if name and name not in parameters and init is not None and fresh(init):
            declared = statement.typ if isinstance(statement,VarDecl) else checker.infer_type(init)
            if declared and (declared.policy_of('+R') in (None, 'Flat') or is_gpu_flat_policy(declared.policy_of('+R'))):
                base = checker.resolve_alias(declared.base)
                if not declared.has('+N') and base.startswith('[') and base.endswith(']') and base[1:-1] in scalar_types:
                    candidates.add(name)

    def names(value):
        if isinstance(value,Identifier):
            reserved.add(value.name)
            escaping.add(value.name)
        elif isinstance(value,Node):
            for field in fields(value):
                names(getattr(value,field.name))
        elif isinstance(value,(list,tuple)):
            for item in value:
                names(item)
        elif isinstance(value,dict):
            for item in value.values():
                names(item)

    def walk(value, escape=False, discarded=False):
        if isinstance(value,Identifier):
            reserved.add(value.name)
            if escape:
                escaping.add(value.name)
            return
        if isinstance(value,(Lambda,FuncDecl)):
            names(value)
            return
        if isinstance(value,ExprStmt):
            walk(value.expr,discarded=True);return
        if discarded and isinstance(value,Block):
            for statement in value.body:walk(statement,discarded=True)
            return
        if discarded and isinstance(value,Guard):
            walk(value.left);walk(value.right,discarded=True);return
        if discarded and isinstance(value,Ternary):
            walk(value.cond);walk(value.then,discarded=True);walk(value.else_,discarded=True);return
        if isinstance(value,(VarDecl,Assignment)):
            target = value.name if isinstance(value,VarDecl) else (
                value.lhs.name if isinstance(value.lhs,Identifier) else None)
            init = value.init if isinstance(value,VarDecl) else value.rhs
            if target:
                assigned[target] = assigned.get(target,0)+1
                inferred = checker.infer_type(init) if init is not None else None
                # Scalar reads cannot retain the container they read.
                scalar_value = inferred is not None and checker.resolve_alias(inferred.base) in scalar_types and not inferred.has('+R')
                if not fresh(init) and not scalar_value:
                    aliases.setdefault(target,set())
                    dependencies = set()
                    def collect(item):
                        if isinstance(item,Identifier):
                            dependencies.add(item.name)
                        elif isinstance(item,Node):
                            for field in fields(item): collect(getattr(item,field.name))
                        elif isinstance(item,(list,tuple)):
                            for child in item: collect(child)
                        elif isinstance(item,dict):
                            for child in item.values(): collect(child)
                    collect(init)
                    aliases[target].update(dependencies)
                    if isinstance(value,VarDecl) and value.typ and value.typ.has('+R'):
                        escaping.update(dependencies)
                walk(init, target in parameters)
            else:
                walk(value.lhs)
                walk(init,True)
            return
        if isinstance(value,Return):
            walk(value.expr,True)
            return
        if isinstance(value,CopyExpr):
            walk(value.obj,bool(value.target_mod and value.target_mod != '+R(Flat)' and not is_gpu_flat_policy(value.target_mod[3:-1] if value.target_mod.startswith('+R(') else None)))
            return
        if isinstance(value,Call):
            # A direct range .on is emitted as an inline synchronous loop,
            # not a stored closure. Walk its body normally; nested lambdas
            # and unknown calls still escape. A shadowed parameter is not
            # eligible for this proof.
            if (discarded and isinstance(value.func,Member) and value.func.attr=='on'
                    and isinstance(value.func.obj,Range) and len(value.args)==1
                    and isinstance(value.args[0],Lambda) and not value.args[0].mods
                    and len(value.args[0].params)<=1 and not value.named_args):
                lam=value.args[0]
                for param in lam.params:
                    pname=param if isinstance(param,str) else param[0] if isinstance(param,tuple) else None
                    if pname is None:
                        names(lam);return
                    reserved.add(pname);escaping.add(pname)
                walk(value.func.obj)
                walk(lam.body,discarded=True)
                return
            local_method = isinstance(value.func,Member) and value.func.attr in (
                'take','drop','skip','slice','push','pop','shift','unshift','includes')
            if isinstance(value.func,Member):
                walk(value.func.obj,not local_method or (escape and value.func.attr not in ('take','drop','skip','slice')))
            else:
                walk(value.func,True)
            # A direct single-parameter copy factory cannot retain its
            # source container. All other calls keep conservative escape
            # behavior, even when their result is known fresh.
            copy_factory = False
            if fresh_call(value):
                sig = checker.call_resolution.get(id(value))
                returned = sig.decl.body[0].expr
                copy_factory = (isinstance(returned, CopyExpr) and len(sig.params) == 1
                                and len(value.args) == 1 and not value.named_args)
            for arg in value.args:
                walk(arg,not copy_factory)
            for arg in (getattr(value,'named_args',None) or {}).values():
                walk(arg,True)
            return
        if isinstance(value,BinOp):
            # Scalar reads and fresh elementwise results do not retain their
            # input container. Unknown operators conservatively escape it.
            read = value.op in ('[]','+','-','*','==','!=','<','>','<=','>=')
            walk(value.left,escape and not read)
            walk(value.right,escape and not read)
            return
        if isinstance(value,Member):
            walk(value.obj,escape and value.attr not in ('len','length','count','capacity'))
            return
        if isinstance(value,Literal) and value.typ == 'list':
            for item in value.value:
                walk(item,True)
            return
        if isinstance(value,Node):
            for field in fields(value):
                walk(getattr(value,field.name),escape)
        elif isinstance(value,(list,tuple)):
            for item in value:
                walk(item,escape)
        elif isinstance(value,dict):
            for item in value.values():
                walk(item,escape)

    for statement in body:walk(statement,discarded=True)
    # Multiple assignments or a shadowed binding are outside this protocol.
    escaping.update(name for name,count in assigned.items() if count != 1)
    pending = list(escaping)
    while pending:
        name = pending.pop()
        for origin in aliases.get(name,()):
            if origin not in escaping:
                escaping.add(origin)
                pending.append(origin)
    return candidates-escaping, set(assigned) | reserved
