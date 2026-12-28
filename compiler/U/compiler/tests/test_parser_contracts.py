"""Cursor, metadata schema and checked copy-depth production contracts."""
import dataclasses,inspect,pathlib,sys
sys.path[:0]=[str(pathlib.Path(__file__).resolve().parents[1]),str(pathlib.Path(__file__).resolve().parent)]
from u2c import ast_nodes as nodes
from u2c.parser import Parser
from u2c.tokenizer import Token,tokenize
from test_parser import shape

def run():
    passed=0
    for prefix in ('/* leading */ ', '/* first */ /* second */ ', ''):
        for operator in ('-','+','*','/','%','^','==','<','>'):
            parser=Parser(tokenize(prefix+'pp /* middle */ '+operator+' /* right */ 1'))
            node=parser.parse_expr()
            assert shape(node)=='(pp '+operator+' 1)',(prefix,operator,shape(node))
            assert not parser.errors,parser.errors
            assert parser.peek(0).kind=='EOF',parser.pos
            passed+=1
    for signal in ('// break','// continue'):
        first=Token('COMMENT','/* ordinary */',1,1)
        event=Token('COMMENT',signal,1,15)
        last=Token('EOF',None,2,1)
        parser=Parser([first,event,last])
        assert parser.peek(0) is event and parser.pos==0
        assert parser.advance() is event and parser.pos==2
        assert parser.advance() is last and parser.pos==3
        passed+=1
    token=Token('OP','-',1,30)
    sequence=[Token('COMMENT','/* first */',1,1),Token('COMMENT','/* second */',1,13),token,Token('COMMENT','/* after */',1,31),Token('EOF',None,1,42)]
    parser=Parser(sequence)
    assert parser.peek(0) is token and parser.pos==0
    assert parser.advance() is token and parser.pos==4
    assert parser.peek(0) is sequence[-1]
    passed+=1
    metadata={nodes.Node:('_raw',),nodes.Assignment:('force_materialize',),nodes.Call:('named_args','explicit_z'),nodes.FuncDecl:('event_types','is_ai','is_abstract'),nodes.ClassDecl:('parent_type_args',),nodes.Import:('connection',),nodes.TemplateLiteral:('invoked','connection')}
    for cls,names in metadata.items():
        fields={field.name:field for field in dataclasses.fields(cls)}
        left,right=cls(),cls()
        for name in names:
            field=fields[name]
            assert (field.init,field.repr,field.compare)==(False,False,False)
            assert name not in inspect.signature(cls).parameters
            assert name+'=' not in repr(left)
            if field.default_factory is not dataclasses.MISSING:
                assert name in vars(left) and id(getattr(left,name))!=id(getattr(right,name))
                value=getattr(left,name)
                if isinstance(value,list):value.append('changed')
                else:value['changed']=None
            else:
                assert name not in vars(left)
                setattr(left,name,'changed')
            assert left==right,(cls.__name__,name)
            passed+=1
    for value in (-2147483648,-1,0,1,2147483647,False,True):
        parser=Parser([])
        assert parser._copy_depth(Token('INT',value,7,9))==int(value)
        assert not parser.errors
        passed+=1
    for value in (-2147483649,2147483648,10**150,'42',1.5,None):
        parser=Parser([])
        assert parser._copy_depth(Token('INT',value,7,9))==1
        assert parser.errors==['Line 7: copy depth requires an I32 integer']
        passed+=1
    for value,valid in ((0,True),(2147483647,True),(2147483648,False),(10**150,False)):
        parser=Parser(tokenize('item.c('+str(value)+')'))
        result=parser.parse_expr()
        assert isinstance(result,nodes.CopyExpr)
        assert bool(parser.errors)!=valid
        assert result.depth==(value if valid else 1)
        passed+=1
    print(str(passed)+' production cursor/metadata/copy-depth contracts passed')
    return True
if __name__=='__main__':sys.exit(0 if run() else 1)
