"""Read a bounded 3D .cube table and emit only validated numeric data."""
from math import isfinite
from pathlib import Path

MAX_BYTES=8*1024**2


def parse_cube(path):
    path=Path(path)
    if path.suffix.lower()!='.cube' or path.stat().st_size>MAX_BYTES:
        raise ValueError('Escolha uma LUT 3D .cube de até 8 MiB.')
    grids=[]
    size=0
    domain={}
    with path.open(encoding='utf-8-sig') as stream:
        for index,row in enumerate(stream):
            if index>300000:
                raise ValueError('A LUT excede o número de linhas permitido.')
            parts=row.split('#',1)[0].split()
            if not parts or parts[0]=='TITLE':
                continue
            if parts[0]=='LUT_3D_SIZE' and len(parts)==2 and not size:
                size=int(parts[1])
                if not 2<=size<=64:
                    raise ValueError('Use uma LUT 3D de 2 a 64 pontos por eixo.')
            elif parts[0] in ('DOMAIN_MIN','DOMAIN_MAX') and len(parts)==4 and not grids:
                domain[parts[0]]=_values(parts[1:])
            elif len(parts)==3 and size and len(grids)<size**3:
                grids.append(_values(parts))
            else:
                raise ValueError('Diretiva ou quantidade de dados .cube inválida.')
    if not size or len(grids)!=size**3:
        raise ValueError('Tabela .cube incompleta.')
    if any(lo>=hi for lo,hi in zip(domain.get('DOMAIN_MIN',(0,0,0)),
                                  domain.get('DOMAIN_MAX',(1,1,1)))):
        raise ValueError('O domínio de entrada da LUT é inválido.')
    rows=[f'LUT_3D_SIZE {size}']
    rows.extend(name+' '+' '.join(f'{v:.9g}' for v in values) for name,values in sorted(domain.items()))
    rows.extend(' '.join(f'{v:.9g}' for v in values) for values in grids)
    return '\n'.join(rows)+'\n'


def _values(parts):
    result=tuple(float(value) for value in parts)
    if any(not isfinite(value) or not -16<=value<=16 for value in result):
        raise ValueError('Valor inválido na tabela .cube.')
    return result
