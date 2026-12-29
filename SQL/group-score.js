function normalizeSpaces(text) {
  return String(text || '').toLowerCase().replace(/\s+/g, ' ').trim();
}

function designationStartsWith(designation, prefixes) {
  return prefixes.some(prefix => designation.startsWith(prefix));
}

function getDropdownSourceScore(row, selectedGroup) {
  if (!selectedGroup) return 0;

  const acronym = normalizeSpaces(row['ASD Acronym']);
  const designation = normalizeSpaces(row.Designation);
  const title = normalizeSpaces(row['Title of Standard']);

  switch (selectedGroup) {
    case 'bsi':
      // Prefer genuine BSI / BS first
      if (acronym === 'bsi') return 5;
      if (designationStartsWith(designation, ['bsi '])) return 4;
      if (designationStartsWith(designation, ['bs '])) return 3;
      return 0;

    case 'iso':
      // Prefer pure ISO first, adopted BS/EN/DIN ISO later
      if (acronym === 'iso') return 5;
      if (designationStartsWith(designation, ['iso '])) return 4;
      if (designationStartsWith(designation, ['en iso '])) return 3;
      if (designationStartsWith(designation, ['bs en iso ', 'din en iso '])) return 2;
      return 0;

    case 'iec':
      // Prefer pure IEC first, adopted BS/EN/DIN IEC later
      if (acronym === 'iec') return 5;
      if (designationStartsWith(designation, ['iec '])) return 4;
      if (designationStartsWith(designation, ['en iec '])) return 3;
      if (designationStartsWith(designation, ['bs en iec ', 'din en iec '])) return 2;
      return 0;

    case 'cen':
      if (acronym === 'cen') return 5;
      if (designationStartsWith(designation, ['cen ', 'cen/'])) return 4;
      if (designationStartsWith(designation, ['cen/tr ', 'cen ts '])) return 3;
      return 0;

    case 'ansi':
      if (acronym === 'ansi') return 5;
      if (designationStartsWith(designation, ['ansi ', 'ansi/'])) return 4;
      return 0;

    case 'iaf':
      if (acronym === 'iaf') return 5;
      if (designationStartsWith(designation, ['iaf '])) return 4;
      return 0;

    case 'echa':
      if (acronym === 'echa') return 5;
      if (designationStartsWith(designation, ['echa '])) return 4;
      return 0;

    case 'ich':
      if (acronym === 'ich') return 5;
      if (designationStartsWith(designation, ['ich '])) return 4;
      return 0;

    case 'ispe':
      if (acronym === 'ispe') return 5;
      if (designationStartsWith(designation, ['ispe '])) return 4;
      return 0;

    case 'nist':
      if (acronym === 'nist') return 5;
      if (designationStartsWith(designation, ['nist '])) return 4;
      return 0;
      
    case 'mdsap':
      if (acronym === 'mdsap') return 5;
      if (designationStartsWith(designation, ['mdsap '])) return 4;
      return 0;

    case 'pics':
      if (acronym === 'pics' || acronym === 'pic/s') return 5;
      if (designationStartsWith(designation, ['pic/s ', 'pics '])) return 4;
      if (title.includes('pic/s')) return 2;
      return 0;

    case 'fda':
      if (designation.includes('consensus')) return 0;
      if (acronym === 'fda') return 5;
      if (designationStartsWith(designation, ['fda '])) return 4;
      if (title.includes('food and drug administration')) return 2;
      return 0;

    case 'fdacs':
      if (acronym === 'fdacs') return 5;
      if (acronym === 'fda consensus' || acronym === 'fda consensus standards') return 4;
      if (designation.includes('consensus')) return 3;
      return 0;

    default:
      if (acronym === selectedGroup) return 5;
      if (designationStartsWith(designation, [selectedGroup + ' ', selectedGroup + '/'])) return 4;
      return 0;
  }
}

