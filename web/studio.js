'use strict';

pdfjsLib.GlobalWorkerOptions.workerSrc = 'vendor/pdfjs-3.11.174/pdf.worker.min.js';

const DOCUMENT_TYPE_OPTIONS = [
  ['purchase_order', 'Bon de commande'],
  ['purchase_order_with_terms', 'Bon de commande avec conditions'],
  ['purchase_order_bundle', 'Regroupement de commandes'],
  ['request_for_quotation', 'Demande de prix'],
  ['quotation', 'Devis / offre'],
  ['order_confirmation', 'Confirmation de commande'],
  ['order_cancellation', 'Annulation de commande'],
  ['invoice', 'Facture'],
  ['credit_note', 'Avoir'],
  ['delivery_note', 'Bon de livraison'],
  ['contract', 'Contrat'],
  ['legal_terms', 'Conditions contractuelles'],
  ['generic_document', 'Document générique'],
  ['__other__', 'Autre…'],
];
const DOCUMENT_TYPE_VALUES = new Set(
  DOCUMENT_TYPE_OPTIONS.filter(([value]) => value !== '__other__').map(([value]) => value),
);
const lineItemTools = globalThis.JinStudioLineItems;
if (!lineItemTools) throw new Error('Le module de gestion des lignes de commande est absent.');
const fieldSelectionTools = globalThis.JinStudioFieldSelection;
if (!fieldSelectionTools) throw new Error('Le module de sélection multiple est absent.');
const MIN_ZOOM = .5;
const MAX_ZOOM = 4;
const ZOOM_STEP = .25;
const OTHER_ANNOTATIONS_VISIBILITY_KEY = 'jin-studio.show-other-annotations';
const LOCAL_DRAFT_PREFIX = 'jin-studio.local-draft.';
const HISTORY_LIMIT = 80;

function storedOtherAnnotationsVisibility() {
  try {
    return window.localStorage.getItem(OTHER_ANNOTATIONS_VISIBILITY_KEY) !== 'false';
  } catch (_) {
    return true;
  }
}

const state = {
  user: null,
  csrfToken: '',
  passwordMinLength: 8,
  studioStatus: null,
  catalog: [],
  documents: [],
  annotationMasks: [],
  datasets: [],
  trainingRuns: [],
  users: [],
  auditEvents: [],
  activeDocument: null,
  openingDocumentId: null,
  fields: [],
  selectedField: -1,
  multiSelectedFields: new Set(),
  pdf: null,
  pdfUrl: '',
  page: 1,
  rendering: false,
  pendingRender: false,
  pendingRenderWaiters: [],
  zoom: 1,
  showOtherAnnotations: storedOtherAnnotationsVisibility(),
  annotationCompartment: 'ALL',
  businessGroup: 'ALL',
  workspaceMode: 'ANNOTATE',
  problemsOnly: false,
  pageTextItems: [],
  regionRequest: 0,
  dirty: false,
  undoStack: [],
  redoStack: [],
  historySnapshot: '',
  savedSnapshot: '',
  localDraftTimer: null,
  localRecovery: null,
  draggedFields: [],
  trainingPoll: null,
};

const $ = id => document.getElementById(id);
const loginPanel = $('loginPanel');
const studioApp = $('studioApp');
const loginError = $('loginError');
const usernameInput = $('usernameInput');
const passwordInput = $('passwordInput');
const connectionBadge = $('connectionBadge');
const documentList = $('documentList');
const documentCount = $('documentCount');
const annotationEmpty = $('annotationEmpty');
const annotationWorkspace = $('annotationWorkspace');
const fieldList = $('fieldList');
const annotationCanvas = $('annotationCanvas');
const pdfCanvas = $('pdfCanvas');
const canvasStage = $('canvasStage');
const showOtherAnnotationsToggle = $('showOtherAnnotationsToggle');
showOtherAnnotationsToggle.checked = state.showOtherAnnotations;

function hasPermission(permission) {
  const permissions = state.user?.permissions || [];
  return permissions.includes('*') || permissions.includes(permission);
}

async function api(path, options = {}) {
  const method = String(options.method || 'GET').toUpperCase();
  const headers = { ...(options.headers || {}) };
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method) && state.csrfToken) {
    headers['X-CSRF-Token'] = state.csrfToken;
  }
  const response = await fetch(`/api/studio${path}`, {
    ...options,
    credentials: 'same-origin',
    headers,
  });
  if (!response.ok) {
    let detail = `Erreur HTTP ${response.status}`;
    try { detail = (await response.json()).detail || detail; } catch (_) { /* response is not JSON */ }
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  const type = response.headers.get('content-type') || '';
  return type.includes('application/json') ? response.json() : response;
}

function showMessage(element, message, tone = '') {
  element.textContent = message;
  element.className = `inline-notice ${tone}`.trim();
  element.classList.toggle('hidden', !message);
}

function showAnnotationFeedback(message, tone = '') {
  showMessage($('annotationMessage'), message, tone);
  showMessage($('annotationActionMessage'), message, tone);
}

function activateSection(sectionName) {
  const target = $(`${sectionName}Section`);
  if (!target) return;
  document.querySelectorAll('.section-tab').forEach(button => {
    button.classList.toggle('active', button.dataset.section === sectionName);
  });
  document.querySelectorAll('.studio-section').forEach(section => section.classList.add('hidden'));
  target.classList.remove('hidden');
}

function statusLabel(status) {
  return status === 'HUMAN_VALIDATED' ? 'Validé' : 'À annoter';
}

function valueText(value) {
  if (value == null) return '';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  return JSON.stringify(value);
}

function effectiveValue(field) {
  if (!field || field.status === 'ABSENT') return '';
  return field.status === 'CORRECTED' ? field.corrected_value : field.extracted_value;
}

function inferLabel(path, explicitRole = '') {
  const normalized = path.toLowerCase();
  const line = /(?:^|\.)(?:lines|line_items)\[\d+\]/.test(normalized);
  const roleMatch = normalized.match(/(?:^|\.)(buyer|supplier|ship_to|deliver_to|delivery_address|bill_to|invoice_to|payer|ship_from)(?:\.|\[|$)/);
  const role = explicitRole || (roleMatch ? {
    buyer: 'BUYER', supplier: 'SUPPLIER', ship_to: 'SHIP_TO',
    deliver_to: 'SHIP_TO', delivery_address: 'SHIP_TO', bill_to: 'BILL_TO',
    invoice_to: 'BILL_TO', payer: 'PAYER', ship_from: 'SHIP_FROM',
  }[roleMatch[1]] : '');
  const component = normalized.split('.').pop().replace(/\[\d+\]$/, '');
  if (/document.*(?:type|class)/.test(normalized)) return 'DOCUMENT_TYPE';
  if (/purchase_order.*number|order_number/.test(normalized)) return 'ORDER_NUMBER';
  if (/purchase_order.*date|order_date/.test(normalized)) return 'ORDER_DATE';
  if (/customer_reference/.test(normalized)) return 'CUSTOMER_REFERENCE';
  if (/customer_agency_code|customer_code/.test(normalized)) return 'CUSTOMER_CODE';
  if (!line && /requested_delivery_date|expected_delivery_date|required_date|delivery_date/.test(normalized)) return 'DELIVERY_DATE';
  if (/offer_number|quote_number/.test(normalized)) return 'OFFER_NUMBER';
  if (/derogation_number/.test(normalized)) return 'DEROGATION_NUMBER';
  if (line && /line_number/.test(normalized)) return 'LINE_ITEM_NUMBER';
  if (line && /material_number|article_number|product_code|reference/.test(normalized)) return 'LINE_ITEM_REFERENCE';
  if (line && /description/.test(normalized)) return 'LINE_ITEM_DESCRIPTION';
  if (line && /quantity/.test(normalized)) return 'LINE_ITEM_QUANTITY';
  if (line && /(?:^|\.)(?:uom|unit)$/.test(normalized)) return 'LINE_ITEM_UNIT';
  if (line && /unit_price|net_unit_price/.test(normalized)) return 'LINE_ITEM_UNIT_PRICE';
  if (line && /line_total|amounts\.total|amounts\.net/.test(normalized)) return 'LINE_ITEM_TOTAL';
  if (line && /requested_delivery_date|delivery_date/.test(normalized)) return 'LINE_ITEM_DELIVERY_DATE';
  if (/additional_charges\[\d+\]/.test(normalized) && /amount|\.net|\.total/.test(normalized)) return 'ADDITIONAL_CHARGE_AMOUNT';
  if (/additional_charges\[\d+\]/.test(normalized) && /description|label|charge_type|\.type/.test(normalized)) return 'ADDITIONAL_CHARGE_LABEL';
  if (/totals.*subtotal/.test(normalized)) return 'TOTAL_SUBTOTAL';
  if (/total.*(?:net|before_tax)|subtotal/.test(normalized)) return 'TOTAL_NET';
  if (/total.*vat|total_tax/.test(normalized)) return 'TOTAL_VAT';
  if (/totals.*amount_due/.test(normalized)) return 'TOTAL_AMOUNT_DUE';
  if (/total.*(?:gross|grand)/.test(normalized)) return 'TOTAL_GROSS';
  if (role && /(?:name|legal_name|party_name|recipient)$/.test(component)) return `${role}_NAME`;
  if (role && /(?:code|party_code)$/.test(component)) return `${role}_CODE`;
  if (role && component === 'vat_number') return `${role}_VAT_NUMBER`;
  if (role && component === 'siren') return `${role}_SIREN`;
  if (role && component === 'siret') return `${role}_SIRET`;
  if (role && ['phone', 'fax', 'email'].includes(component)) return `${role}_CONTACT_${component.toUpperCase()}`;
  const roleAddressComponents = {
    building: 'BUILDING', residence: 'RESIDENCE', entry: 'ENTRY', floor: 'FLOOR',
    unit: 'UNIT', house_number: 'HOUSE_NUMBER', house_number_suffix: 'HOUSE_NUMBER_SUFFIX',
    street_type: 'STREET_TYPE', street_name: 'STREET_NAME', street: 'STREET',
    industrial_zone: 'INDUSTRIAL_ZONE', activity_park: 'ACTIVITY_PARK',
    place_name: 'PLACE_NAME', postal_box: 'POSTAL_BOX', tsa: 'TSA', cs: 'CS',
    postal_routing_code: 'POSTAL_ROUTING_CODE', postal_code: 'POSTAL_CODE',
    city: 'CITY', cedex_number: 'CEDEX_NUMBER', country: 'COUNTRY',
    country_code: 'COUNTRY_CODE',
  };
  if (role && roleAddressComponents[component] && /address|components/.test(normalized)) {
    return `${role}_${roleAddressComponents[component]}`;
  }
  if (!role && component === 'vat_number') return 'VAT_NUMBER';
  if (!role && component === 'siren') return 'SIREN';
  if (!role && component === 'siret') return 'SIRET';
  // Address components are only useful ground truth when the business role is
  // known.  Never recreate the legacy ADDRESS_* singleton family here.
  return '';
}

function normalizedEvidence(value) {
  const evidence = value && typeof value === 'object' ? value.evidence : null;
  if (!evidence || !Array.isArray(evidence.bbox) || evidence.bbox.length !== 4) return null;
  const space = String(evidence.bbox_space || evidence.coordinate_space || '').toLowerCase();
  if (!['normalized', 'layoutlm', '1000'].includes(space)) return null;
  return { page: Number(evidence.page || 1), bbox: evidence.bbox.map(Number) };
}

function firstFramedFieldIndex(fields) {
  const index = fields.findIndex(field => (
    Number(field?.evidence?.page || 0) > 0
    && Array.isArray(field?.evidence?.bbox)
    && field.evidence.bbox.length === 4
    && field.evidence.bbox.every(Number.isFinite)
  ));
  return index >= 0 ? index : (fields.length ? 0 : -1);
}

function studioExtractionRoot(extraction) {
  return extraction?.normalized_output && typeof extraction.normalized_output === 'object'
    && !Array.isArray(extraction.normalized_output)
    ? extraction.normalized_output : extraction;
}

function extractFields(extraction) {
  const found = [];
  const seen = new Set();
  const seenIdentifiers = new Set();
  const ignored = new Set([
    'confidence', 'source', 'bbox', 'page', 'evidence', 'normalization', 'verification',
    'requires_review', 'raw_value', 'source_text', 'source_path', 'cell_id',
    'ban_verification', 'clean_address', 'quality', 'reference_data', 'output_audit',
    'matched_components', 'suggested_components', 'warnings', 'alternatives',
  ]);

  function add(path, label, value, evidence = null) {
    if (!label || seen.has(path) || value == null || value === '') return;
    const identifier = /(?:^|_)(?:VAT_NUMBER|SIREN|SIRET)$/.test(label);
    const identifierKey = `${label}:${normalizedComparable(value)}`;
    if (identifier && seenIdentifiers.has(identifierKey)) return;
    seen.add(path);
    if (identifier) seenIdentifiers.add(identifierKey);
    found.push({
      path,
      label,
      status: 'UNREVIEWED',
      extracted_value: value,
      corrected_value: null,
      evidence,
      comment: '',
    });
  }

  function addLineItemFields(lines) {
    for (const field of lineItemTools.preannotate(lines, normalizedEvidence)) {
      add(field.path, field.label, field.extracted_value, field.evidence);
    }
  }

  function visit(value, path, inheritedRole = '', suppressedAddressKeys = new Set()) {
    if (value == null) return;
    if (Array.isArray(value)) {
      value.forEach((item, index) => visit(
        item,
        `${path}[${index}]`,
        inheritedRole,
        suppressedAddressKeys,
      ));
      return;
    }
    if (typeof value !== 'object') {
      add(path, inferLabel(path, inheritedRole), value);
      return;
    }
    const roleName = String(value.role || value.party_role || '').toLowerCase();
    const contextualRole = {
      buyer: 'BUYER', supplier: 'SUPPLIER', ship_to: 'SHIP_TO', deliver_to: 'SHIP_TO',
      delivery_address: 'SHIP_TO', bill_to: 'BILL_TO', invoice_to: 'BILL_TO',
      payer: 'PAYER', ship_from: 'SHIP_FROM',
    }[roleName] || inheritedRole;
    const localSuppressed = new Set(suppressedAddressKeys);
    const warnings = Array.isArray(value.warnings)
      ? value.warnings.map(item => String(item || '').toLowerCase())
      : [];
    if (warnings.includes('country_inferred_from_postal_pattern')) {
      localSuppressed.add('country');
      localSuppressed.add('country_code');
    }
    if (warnings.includes('untyped_postal_routing_code_inferred')) {
      localSuppressed.add('postal_routing_code');
    }
    if (Object.prototype.hasOwnProperty.call(value, 'value')) {
      const valueLabel = inferLabel(path, contextualRole);
      if (valueLabel) {
        add(path, valueLabel, value.value, normalizedEvidence(value));
        return;
      }
    }
    for (const [key, child] of Object.entries(value)) {
      if (ignored.has(key)) continue;
      if (localSuppressed.has(key)) continue;
      if (path === 'order' && key === 'line_items') {
        if (Array.isArray(child)) addLineItemFields(child);
        continue;
      }
      visit(child, path ? `${path}.${key}` : key, contextualRole, localSuppressed);
    }
  }

  visit(studioExtractionRoot(extraction), '');
  return lineItemTools.deduplicate(found);
}

function catalogName(label) {
  return state.catalog.find(item => item.label === label)?.name || label;
}

function catalogHelp(label) {
  return state.catalog.find(item => item.label === label)?.help
    || 'Encadrez uniquement la valeur imprimée correspondant à ce champ, sans les libellés ni les champs voisins.';
}

function catalogExample(label) {
  return state.catalog.find(item => item.label === label)?.example
    || 'Dans « Libellé : VALEUR », encadrez uniquement « VALEUR ».';
}

function catalogDefaultPath(label) {
  if (lineItemTools.isLineItemLabel(label)) return lineItemTools.canonicalPath(label, 0);
  return state.catalog.find(item => item.label === label)?.defaultPath
    || `manual.${String(label || 'field').toLowerCase()}`;
}

function fieldLineIndex(field) {
  return lineItemTools.indexFromPath(field?.path);
}

function fieldDisplayName(field) {
  const index = fieldLineIndex(field);
  return index >= 0
    ? `L${index + 1} · ${catalogName(field.label)}`
    : catalogName(field.label);
}

function fieldCompartment(field) {
  if (lineItemTools.isLineItemLabel(field?.label) || fieldLineIndex(field) >= 0) {
    return 'LINE_ITEMS';
  }
  const explicit = String(field?.compartment || '').toUpperCase();
  if (explicit === 'HEADER' || explicit === 'FOOTER') return explicit;
  const label = String(field?.label || '');
  if (
    label.startsWith('TOTAL_')
    || label.startsWith('ADDITIONAL_CHARGE_')
    || /(?:^|_)(?:VAT_NUMBER|SIREN|SIRET)$/.test(label)
  ) return 'FOOTER';
  return 'HEADER';
}

const BUSINESS_GROUPS = Object.freeze([
  ['GENERAL', 'Informations générales'],
  ['BUYER', 'Client / acheteur'],
  ['SUPPLIER', 'Fournisseur'],
  ['SHIP_TO', 'Adresse de livraison'],
  ['BILL_TO', 'Adresse de facturation'],
  ['PAYER', 'Payeur'],
  ['SHIP_FROM', 'Expéditeur'],
  ['TOTALS', 'Frais et totaux'],
  ['LEGAL', 'Identifiants légaux'],
  ['LINE_ITEMS', 'Lignes de commande'],
  ['OTHER', 'Autres champs'],
]);
const BUSINESS_GROUP_NAMES = new Map(BUSINESS_GROUPS);
const BUSINESS_GROUP_RANK = new Map(BUSINESS_GROUPS.map(([key], index) => [key, index]));

function fieldBusinessGroup(field) {
  if (fieldCompartment(field) === 'LINE_ITEMS') return 'LINE_ITEMS';
  const label = String(field?.label || '').toUpperCase();
  for (const role of ['BUYER', 'SUPPLIER', 'SHIP_TO', 'BILL_TO', 'PAYER', 'SHIP_FROM']) {
    if (label.startsWith(`${role}_`)) return role;
  }
  if (label.startsWith('TOTAL_') || label.startsWith('ADDITIONAL_CHARGE_')) return 'TOTALS';
  if (/(?:^|_)(?:VAT_NUMBER|SIREN|SIRET)$/.test(label)) return 'LEGAL';
  if (fieldCompartment(field) === 'FOOTER') return 'LEGAL';
  if (
    label === 'DOCUMENT_TYPE'
    || label === 'ORDER_NUMBER'
    || label === 'ORDER_DATE'
    || label === 'DELIVERY_DATE'
    || label === 'CUSTOMER_REFERENCE'
    || label === 'CUSTOMER_CODE'
    || label === 'OFFER_NUMBER'
    || label === 'DEROGATION_NUMBER'
  ) return 'GENERAL';
  return 'OTHER';
}

function businessGroupName(group) {
  return BUSINESS_GROUP_NAMES.get(group) || group;
}

function boxesOverlap(left, right) {
  return Math.min(left[2], right[2]) > Math.max(left[0], right[0])
    && Math.min(left[3], right[3]) > Math.max(left[1], right[1]);
}

function annotationTrainingIssues(fields) {
  const issues = [];
  const active = [];
  fields.forEach((field, fieldIndex) => {
    if (!['CONFIRMED', 'CORRECTED'].includes(String(field.status || '').toUpperCase())) return;
    const evidence = field.evidence;
    if (!evidence || !Array.isArray(evidence.bbox) || evidence.bbox.length !== 4) {
      issues.push({
        fieldIndex,
        code: 'MISSING_SOURCE_REGION',
        message: 'le champ confirmé ne possède pas de rectangle source dans le PDF',
      });
      return;
    }
    active.push({ field, fieldIndex });
  });

  active.forEach((left, position) => {
    active.slice(position + 1).forEach(right => {
      if (Number(left.field.evidence.page) !== Number(right.field.evidence.page)) return;
      const leftBox = left.field.evidence.bbox.map(Number);
      const rightBox = right.field.evidence.bbox.map(Number);
      const identical = leftBox.every((value, index) => value === rightBox[index]);
      if (identical) {
        issues.push({
          fieldIndex: left.fieldIndex,
          otherFieldIndex: right.fieldIndex,
          code: left.field.label === right.field.label
            ? 'DUPLICATE_SOURCE_REGION'
            : 'CONFLICTING_REGION_LABELS',
          message: left.field.label === right.field.label
            ? 'la même zone source est utilisée par deux champs distincts'
            : 'la même zone source porte deux étiquettes incompatibles',
        });
        return;
      }
      const leftMatch = String(left.field.label || '').match(
        /^(BUYER|SUPPLIER|SHIP_TO|BILL_TO|PAYER|SHIP_FROM)_(.+)$/,
      );
      const rightMatch = String(right.field.label || '').match(
        /^(BUYER|SUPPLIER|SHIP_TO|BILL_TO|PAYER|SHIP_FROM)_(.+)$/,
      );
      if (!leftMatch || !rightMatch || leftMatch[1] !== rightMatch[1]) return;
      const suffixes = new Set([leftMatch[2], rightMatch[2]]);
      if (
        suffixes.has('STREET')
        && ['HOUSE_NUMBER', 'HOUSE_NUMBER_SUFFIX', 'STREET_TYPE', 'STREET_NAME']
          .some(suffix => suffixes.has(suffix))
        && boxesOverlap(leftBox, rightBox)
      ) {
        issues.push({
          fieldIndex: left.fieldIndex,
          otherFieldIndex: right.fieldIndex,
          code: 'OVERLAPPING_COMPOSITE_STREET',
          message: 'la voie complète chevauche un de ses composants atomiques',
        });
      }
    });
  });
  return issues;
}

function compartmentName(compartment) {
  return {
    HEADER: 'En-têtes',
    LINE_ITEMS: 'Lignes de commande',
    FOOTER: 'Pied de page',
  }[compartment] || 'Tous les champs';
}

function duplicateLabelExists(label, excludedIndex = -1, proposedLineIndex = null) {
  if (!label) return false;
  if (!lineItemTools.isLineItemLabel(label)) {
    return state.fields.some((field, index) => index !== excludedIndex && field.label === label);
  }
  const lineIndex = proposedLineIndex == null || proposedLineIndex < 0 ? 0 : proposedLineIndex;
  return state.fields.some((field, index) => (
    index !== excludedIndex
    && field.label === label
    && fieldLineIndex(field) === lineIndex
  ));
}

function createCompartmentHeader(compartment, count) {
  const header = document.createElement('div');
  header.className = 'annotation-compartment-header';
  const title = document.createElement('strong');
  title.textContent = compartmentName(compartment);
  const summary = document.createElement('span');
  summary.textContent = `${count} champ${count > 1 ? 's' : ''}`;
  header.append(title, summary);
  return header;
}

function contextualPath(template, previousPath = '') {
  let path = template;
  for (const collection of ['line_items', 'additional_charges', 'addresses', 'tax_identifiers']) {
    if (!path.includes(`${collection}[0]`)) continue;
    const match = String(previousPath).match(new RegExp(`${collection}\\[(\\d+)\\]`));
    if (match) path = path.replace(`${collection}[0]`, `${collection}[${match[1]}]`);
  }
  return path;
}

function availableCanonicalPath(label, previousPath = '', excludedIndex = -1) {
  const base = contextualPath(catalogDefaultPath(label), previousPath);
  const used = new Set(
    state.fields
      .filter((_, index) => index !== excludedIndex)
      .map(item => item.path),
  );
  if (!used.has(base)) return base;

  const collectionMatch = base.match(/(line_items|additional_charges|addresses|tax_identifiers)\[(\d+)\]/);
  if (collectionMatch) {
    for (let index = Number(collectionMatch[2]) + 1; index < 10000; index += 1) {
      const candidate = base.replace(
        `${collectionMatch[1]}[${collectionMatch[2]}]`,
        `${collectionMatch[1]}[${index}]`,
      );
      if (!used.has(candidate)) return candidate;
    }
  }

  for (let occurrence = 2; occurrence < 10000; occurrence += 1) {
    const candidate = base.endsWith('.value')
      ? `${base.slice(0, -6)}.alternatives[${occurrence - 1}].value`
      : `${base}.alternatives[${occurrence - 1}]`;
    if (!used.has(candidate)) return candidate;
  }
  return base;
}

function addLineItemField(lineIndex) {
  const existing = new Set(
    state.fields
      .filter(field => fieldLineIndex(field) === lineIndex)
      .map(field => field.label),
  );
  const label = lineItemTools.FIELD_ORDER.find(candidate => !existing.has(candidate));
  if (!label) {
    return showMessage(
      $('annotationMessage'),
      `Tous les champs de la ligne ${lineIndex + 1} sont déjà présents.`,
      'error',
    );
  }
  const lastLineField = state.fields.reduce(
    (last, field, index) => fieldLineIndex(field) === lineIndex ? index : last,
    -1,
  );
  const insertionIndex = lastLineField + 1;
  state.fields.splice(insertionIndex, 0, lineItemTools.createField(label, lineIndex));
  state.selectedField = insertionIndex;
  state.businessGroup = 'LINE_ITEMS';
  markDirty();
  renderFields();
  fieldList.querySelector(`[data-index="${insertionIndex}"]`)?.scrollIntoView({
    behavior: 'smooth', block: 'center',
  });
}

function addLineItem() {
  const lineIndex = lineItemTools.nextIndex(state.fields);
  const fields = lineItemTools.createLine(lineIndex);
  const lastLineField = state.fields.reduce(
    (last, field, index) => fieldLineIndex(field) >= 0 ? index : last,
    -1,
  );
  const firstIndex = lastLineField >= 0 ? lastLineField + 1 : state.fields.length;
  state.fields.splice(firstIndex, 0, ...fields);
  state.selectedField = firstIndex;
  state.businessGroup = 'LINE_ITEMS';
  if (state.annotationCompartment !== 'ALL') {
    state.annotationCompartment = 'LINE_ITEMS';
    $('annotationCompartmentFilter').value = 'LINE_ITEMS';
  }
  markDirty();
  renderFields();
  fieldList.querySelector(`[data-index="${firstIndex}"]`)?.scrollIntoView({
    behavior: 'smooth', block: 'center',
  });
  showMessage(
    $('annotationMessage'),
    `Ligne de commande ${lineIndex + 1} ajoutée avec l’index JSON line_items[${lineIndex}].`,
    'success',
  );
}

function compactLineItemIndexes(selectedField = state.fields[state.selectedField]) {
  state.fields = lineItemTools.compact(state.fields);
  const selectedIndex = selectedField ? state.fields.indexOf(selectedField) : -1;
  if (selectedIndex >= 0) state.selectedField = selectedIndex;
}

function clearMultiFieldSelection() {
  state.multiSelectedFields.clear();
}

function removeLineItem(lineIndex) {
  const lineFields = state.fields.filter(field => fieldLineIndex(field) === lineIndex);
  if (!lineFields.length) return;
  if (state.fields.length === lineFields.length) {
    return showMessage(
      $('annotationMessage'),
      'Une annotation doit conserver au moins un champ.',
      'error',
    );
  }
  const meaningful = lineFields.some(field => (
    field.status !== 'UNREVIEWED' || field.corrected_value || field.comment
  ));
  if (meaningful && !window.confirm(
    `Retirer entièrement la ligne de commande ${lineIndex + 1} et ses ${lineFields.length} champs ?`,
  )) return;
  clearMultiFieldSelection();
  state.fields = state.fields.filter(field => fieldLineIndex(field) !== lineIndex);
  compactLineItemIndexes();
  state.selectedField = Math.min(state.selectedField, state.fields.length - 1);
  markDirty();
  renderFields();
}

async function enterStudio(user) {
  state.user = user;
  state.csrfToken = user.csrfToken || '';
  loginPanel.classList.add('hidden');
  studioApp.classList.remove('hidden');
  $('logoutButton').classList.remove('hidden');
  $('changePasswordButton').classList.remove('hidden');
  connectionBadge.textContent = user.displayName || user.username;
  connectionBadge.className = 'badge';
  $('reviewerIdentity').textContent = `${user.displayName || user.username} · ${user.username}`;
  applyPermissions();
  const catalog = await api('/field-catalog');
  state.catalog = catalog.fields || [];
  await loadStudioStatus();
  await Promise.all([loadDocuments(), loadAnnotationMasks(), loadDatasets(), loadTrainingRuns()]);
  if (hasPermission('users.manage')) await Promise.all([
    loadUsers(),
    loadAuditEvents(),
    loadServiceTokenStatus(),
    loadNamedServiceTokens(),
  ]);
  if (!state.trainingPoll) {
    state.trainingPoll = window.setInterval(() => {
      if (!document.hidden && state.user) loadTrainingRuns().catch(() => {});
    }, 10000);
  }
}

function applyPermissions() {
  const canAnnotate = hasPermission('annotations.draft');
  $('documentInput').parentElement.classList.toggle('hidden', !hasPermission('documents.write'));
  $('addFieldButton').classList.toggle('hidden', !canAnnotate);
  $('addFieldTopButton').classList.toggle('hidden', !canAnnotate);
  $('addLineItemButton').classList.toggle('hidden', !canAnnotate);
  $('confirmAllButton').classList.toggle('hidden', !canAnnotate);
  $('saveAnnotationMaskButton').classList.toggle('hidden', !canAnnotate);
  $('applyAnnotationMaskButton').classList.toggle('hidden', !canAnnotate);
  $('rereadWithModelButton').classList.toggle('hidden', !canAnnotate);
  $('saveDraftButton').classList.toggle('hidden', !canAnnotate);
  $('validateButton').classList.toggle('hidden', !hasPermission('annotations.validate'));
  $('createDatasetButton').classList.toggle('hidden', !hasPermission('datasets.write'));
  $('usersTab').classList.toggle('hidden', !hasPermission('users.manage'));
}

async function connect() {
  const username = usernameInput.value.trim();
  const password = passwordInput.value;
  if (!username || !password) return;
  loginError.classList.add('hidden');
  try {
    const payload = await api('/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
    passwordInput.value = '';
    await enterStudio(payload.user);
  } catch (error) {
    loginError.textContent = error.message;
    loginError.classList.remove('hidden');
  }
}

async function restoreSession() {
  try {
    const payload = await api('/auth/me');
    await enterStudio(payload.user);
  } catch (_) {
    state.user = null;
    state.csrfToken = '';
    loginPanel.classList.remove('hidden');
  }
}

async function logout() {
  try { await api('/auth/logout', { method: 'POST' }); } catch (_) { /* local cleanup still applies */ }
  state.user = null;
  state.csrfToken = '';
  if (state.trainingPoll) window.clearInterval(state.trainingPoll);
  state.trainingPoll = null;
  studioApp.classList.add('hidden');
  loginPanel.classList.remove('hidden');
  $('logoutButton').classList.add('hidden');
  $('changePasswordButton').classList.add('hidden');
  connectionBadge.textContent = 'Non connecté';
  connectionBadge.className = 'badge muted';
  passwordInput.value = '';
  clearServiceTokenView();
}

async function changeOwnPassword() {
  const currentPassword = window.prompt('Mot de passe actuel');
  if (currentPassword == null) return;
  const newPassword = window.prompt(`Nouveau mot de passe (${state.passwordMinLength} caractères minimum)`);
  if (newPassword == null) return;
  const confirmation = window.prompt('Confirmez le nouveau mot de passe');
  if (confirmation !== newPassword) {
    window.alert('Les mots de passe ne correspondent pas.');
    return;
  }
  if (newPassword.length < state.passwordMinLength) {
    window.alert(`Le mot de passe doit contenir au moins ${state.passwordMinLength} caractères.`);
    return;
  }
  try {
    await api('/auth/change-password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ currentPassword, newPassword }),
    });
    await logout();
    loginError.textContent = 'Mot de passe modifié. Reconnectez-vous.';
    loginError.classList.remove('hidden');
  } catch (error) {
    window.alert(error.message);
  }
}

async function loadDocuments() {
  const payload = await api('/documents?limit=1000');
  state.documents = payload.items || [];
  renderDocumentList();
  renderDatasetReadiness();
}

function renderDocumentList() {
  const query = $('documentSearch').value.trim().toLowerCase();
  const status = $('documentStatusFilter').value;
  const visible = state.documents.filter(document => (
    (!query || document.filename.toLowerCase().includes(query) || document.documentId.includes(query))
    && (!status || document.status === status)
  ));
  documentList.replaceChildren();
  for (const item of visible) {
    const button = document.createElement('button');
    button.type = 'button';
    button.dataset.documentId = item.documentId;
    button.className = `document-item ${state.activeDocument?.documentId === item.documentId ? 'active' : ''}`;
    const name = document.createElement('strong');
    name.textContent = item.filename;
    const meta = document.createElement('div');
    meta.className = 'document-meta';
    const statusEl = document.createElement('span');
    statusEl.textContent = statusLabel(item.status);
    const date = document.createElement('span');
    date.textContent = String(item.updatedAt || '').slice(0, 10);
    meta.append(statusEl, date);
    const progress = document.createElement('span');
    progress.className = 'document-open-progress hidden';
    progress.textContent = 'Ouverture en cours…';
    button.append(name, meta, progress);
    button.addEventListener('click', () => {
      if (
        state.dirty
        && state.activeDocument?.documentId !== item.documentId
        && !window.confirm('Des modifications ne sont pas enregistrées. Changer de document ?')
      ) return;
      openDocument(item.documentId).catch(error => {
        console.error('Impossible d\'ouvrir le document JIN Studio.', error);
        const message = `Impossible d'ouvrir le document : ${error.message}`;
        showMessage($('documentOpenStatus'), message, 'error');
        showAnnotationFeedback(message, 'error');
      });
    });
    documentList.appendChild(button);
  }
  documentCount.textContent = `${state.documents.length} document${state.documents.length > 1 ? 's' : ''}`;
  updateDocumentOpenIndicators();
}

function updateDocumentOpenIndicators() {
  for (const button of documentList.querySelectorAll('.document-item')) {
    const opening = button.dataset.documentId === state.openingDocumentId;
    button.disabled = Boolean(state.openingDocumentId);
    button.classList.toggle('opening', opening);
    button.setAttribute('aria-busy', String(opening));
    button.querySelector('.document-open-progress').classList.toggle('hidden', !opening);
  }
}

function setDocumentOpenPhase(message) {
  const filename = state.documents.find(item => item.documentId === state.openingDocumentId)?.filename
    || state.openingDocumentId || 'Document';
  $('documentOpenPhase').textContent = message;
  $('documentOpenFilename').textContent = filename;
  showMessage($('documentOpenStatus'), `${message} ${filename}`);
}

function startDocumentOpening(documentId) {
  state.openingDocumentId = documentId;
  setDocumentOpenPhase('Ouverture du document…');
  $('documentOpenOverlay').classList.remove('hidden');
  annotationWorkspace.setAttribute('aria-busy', 'true');
  updateDocumentOpenIndicators();
}

function finishDocumentOpening() {
  state.openingDocumentId = null;
  $('documentOpenOverlay').classList.add('hidden');
  annotationWorkspace.removeAttribute('aria-busy');
  showMessage($('documentOpenStatus'), '');
  updateDocumentOpenIndicators();
}

async function extractWithJinModel(file, filename = 'document.pdf') {
  const extractionForm = new FormData();
  extractionForm.append('file', file, filename);
  const response = await fetch('/api/extract?view=clean', {
    method: 'POST',
    body: extractionForm,
    credentials: 'same-origin',
    headers: { 'X-CSRF-Token': state.csrfToken },
  });
  if (!response.ok) {
    let detail = `Extraction JIN impossible (${response.status})`;
    try {
      const payload = await response.json();
      detail = payload.detail || payload.error || detail;
    } catch (_) { /* response is not JSON */ }
    throw new Error(detail);
  }
  return response.json();
}

async function uploadDocument(file) {
  if (!file) return;
  const uploadState = $('uploadState');
  showMessage(uploadState, 'Extraction JIN en cours…');
  try {
    const extraction = await extractWithJinModel(file, file.name);

    showMessage(uploadState, 'Création du dossier d’annotation…');
    const form = new FormData();
    form.append('file', file);
    form.append('extraction_json', JSON.stringify(extraction));
    form.append('source_json', JSON.stringify({ source: 'jin_studio_upload', importedAt: new Date().toISOString() }));
    const created = await api('/documents', { method: 'POST', body: form });
    showMessage(uploadState, 'Document prêt à annoter.', 'success');
    await loadDocuments();
    await openDocument(created.documentId);
  } catch (error) {
    showMessage(uploadState, error.message, 'error');
  } finally {
    $('documentInput').value = '';
  }
}

async function rereadWithJinModel() {
  if (!state.activeDocument || !editableAnnotation()) return;
  const warning = state.dirty
    ? 'Les modifications locales non enregistrées seront remplacées. '
    : '';
  if (!window.confirm(
    `${warning}JIN-model va relire le PDF et remplacer la préannotation affichée. `
    + 'Le résultat restera non vérifié et ne sera pas enregistré automatiquement. Continuer ?',
  )) return;

  const button = $('rereadWithModelButton');
  const previousText = button.textContent;
  button.disabled = true;
  button.textContent = 'Relecture en cours…';
  showMessage($('annotationMessage'), 'JIN-model relit le document complet…');
  try {
    const response = await api(
      `/documents/${encodeURIComponent(state.activeDocument.documentId)}/pdf`,
    );
    const blob = await response.blob();
    const extraction = await extractWithJinModel(
      blob,
      state.activeDocument.filename || 'document.pdf',
    );
    showMessage($('annotationMessage'), 'JIN-model localise les valeurs dans le PDF…');
    const proposal = await api(
      `/documents/${encodeURIComponent(state.activeDocument.documentId)}/preannotation`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ extraction }),
      },
    );
    const fields = lineItemTools.compact(
      (proposal.fields || []).map(item => structuredClone(item)),
    );
    if (!fields.length) throw new Error('JIN-model n’a trouvé aucun champ annotable dans ce document.');

    state.activeDocument.extraction = extraction;
    state.fields = fields;
    state.selectedField = firstFramedFieldIndex(fields);
    clearMultiFieldSelection();
    state.annotationCompartment = 'ALL';
    $('annotationCompartmentFilter').value = 'ALL';
    markDirty();
    renderFields();
    await selectField(state.selectedField);
    showMessage(
      $('annotationMessage'),
      `${fields.length} champ(s) relus par JIN-model, dont ${Number(proposal.framedFieldCount || 0)} avec un cadre. `
      + 'Contrôlez-les puis enregistrez le brouillon ou validez.',
      'success',
    );
  } catch (error) {
    showMessage($('annotationMessage'), error.message, 'error');
  } finally {
    button.disabled = false;
    button.textContent = previousText;
  }
}

async function openDocument(documentId) {
  if (state.openingDocumentId) return;
  startDocumentOpening(documentId);
  try {
    await openDocumentContents(documentId);
  } finally {
    finishDocumentOpening();
  }
}

async function openDocumentContents(documentId) {
  const document = await api(`/documents/${encodeURIComponent(documentId)}`);
  setDocumentOpenPhase('Préparation des champs…');
  state.activeDocument = document;
  const latestAnnotation = document.latestAnnotation;
  state.fields = latestAnnotation?.field_annotations?.map(item => structuredClone(item))
    || extractFields(document.extraction || {});
  state.fields = lineItemTools.compact(state.fields);
  state.selectedField = firstFramedFieldIndex(state.fields);
  clearMultiFieldSelection();
  state.annotationCompartment = 'ALL';
  $('annotationCompartmentFilter').value = 'ALL';
  state.businessGroup = 'ALL';
  state.problemsOnly = false;
  $('problemsOnlyToggle').checked = false;
  state.zoom = 1;
  state.pageTextItems = [];
  state.dirty = false;
  $('reviewerIdentity').textContent = `${state.user.displayName || state.user.username} · ${state.user.username}`;
  $('annotationNote').value = document.latestAnnotation?.note || '';
  $('annotationNote').disabled = !(hasPermission('annotations.draft') || hasPermission('annotations.validate'));
  $('activeFilename').textContent = document.filename;
  $('activeHash').textContent = `SHA-256 ${document.pdfSha256}`;
  $('activeStatus').textContent = statusLabel(document.status);
  $('activeStatus').className = `badge ${document.status === 'DRAFT' ? 'draft' : ''}`;
  $('activeStatus').title = '';
  $('annotationSaveState').textContent = 'Toutes les modifications sont enregistrées sur le serveur';
  resetAnnotationHistory();
  prepareLocalRecovery();
  showMessage($('annotationMaskMessage'), '');
  annotationEmpty.classList.add('hidden');
  annotationWorkspace.classList.remove('hidden');
  renderDocumentList();
  let fieldRenderError = null;
  try {
    renderFields();
  } catch (error) {
    fieldRenderError = error;
    console.error('Impossible d\'afficher les champs d\'annotation.', error);
  }
  let pdfRenderError = null;
  try {
    setDocumentOpenPhase('Chargement et affichage du PDF…');
    await loadPdf(documentId);
    if (state.selectedField >= 0) await selectField(state.selectedField);
  } catch (error) {
    pdfRenderError = error;
    console.error('Impossible d\'afficher le PDF d\'annotation.', error);
  }
  renderAnnotationMasks();
  showAnnotationFeedback('');
  if (fieldRenderError || pdfRenderError) {
    const failures = [
      fieldRenderError ? `champs (${fieldRenderError.message})` : '',
      pdfRenderError ? `PDF (${pdfRenderError.message})` : '',
    ].filter(Boolean).join(' et ');
    throw new Error(`Affichage incomplet : ${failures}`);
  }
}

function editableAnnotation() {
  return hasPermission('annotations.draft') || hasPermission('annotations.validate');
}

function updateJsonPreview() {
  const preview = $('annotationJsonPreview');
  if (!preview || !state.activeDocument) return;
  preview.textContent = JSON.stringify(annotationPayload('DRAFT'), null, 2);
}

function annotationHistorySnapshot() {
  return JSON.stringify({
    fields: state.fields,
    note: $('annotationNote').value,
  });
}

function updateHistoryControls() {
  $('undoAnnotationButton').disabled = state.undoStack.length === 0;
  $('redoAnnotationButton').disabled = state.redoStack.length === 0;
}

function updateDirtyVisual() {
  $('activeStatus').classList.toggle('dirty', state.dirty);
  $('activeStatus').title = state.dirty ? 'Modifications locales non enregistrées sur le serveur' : '';
}

function resetAnnotationHistory() {
  state.undoStack = [];
  state.redoStack = [];
  state.historySnapshot = annotationHistorySnapshot();
  state.savedSnapshot = state.historySnapshot;
  updateHistoryControls();
}

function localDraftKey(documentId = state.activeDocument?.documentId) {
  return documentId ? `${LOCAL_DRAFT_PREFIX}${documentId}` : '';
}

function removeLocalDraft(documentId = state.activeDocument?.documentId) {
  const key = localDraftKey(documentId);
  if (!key) return;
  try { window.localStorage.removeItem(key); } catch (_) { /* Storage can be disabled. */ }
}

function persistLocalDraft() {
  state.localDraftTimer = null;
  if (!state.activeDocument) return;
  if (!state.dirty) {
    removeLocalDraft();
    $('annotationSaveState').textContent = 'Toutes les modifications sont enregistrées sur le serveur';
    return;
  }
  try {
    window.localStorage.setItem(localDraftKey(), JSON.stringify({
      documentId: state.activeDocument.documentId,
      pdfSha256: state.activeDocument.pdfSha256,
      savedAt: new Date().toISOString(),
      snapshot: state.historySnapshot,
    }));
    $('annotationSaveState').textContent = `Brouillon local sécurisé à ${new Date().toLocaleTimeString('fr-FR')}`;
  } catch (_) {
    $('annotationSaveState').textContent = 'Sauvegarde locale indisponible';
  }
}

function scheduleLocalDraft() {
  if (state.localDraftTimer) window.clearTimeout(state.localDraftTimer);
  state.localDraftTimer = window.setTimeout(persistLocalDraft, 350);
}

function restoreHistorySnapshot(snapshot) {
  const parsed = JSON.parse(snapshot);
  const active = state.fields[state.selectedField];
  const activePath = active?.path;
  state.fields = lineItemTools.compact((parsed.fields || []).map(field => structuredClone(field)));
  $('annotationNote').value = parsed.note || '';
  clearMultiFieldSelection();
  state.selectedField = Math.max(0, state.fields.findIndex(field => field.path === activePath));
  state.historySnapshot = snapshot;
  state.dirty = snapshot !== state.savedSnapshot;
  updateDirtyVisual();
  updateHistoryControls();
  scheduleLocalDraft();
  renderFields();
}

function undoAnnotation() {
  if (!state.undoStack.length) return;
  state.redoStack.push(state.historySnapshot);
  restoreHistorySnapshot(state.undoStack.pop());
}

function redoAnnotation() {
  if (!state.redoStack.length) return;
  state.undoStack.push(state.historySnapshot);
  restoreHistorySnapshot(state.redoStack.pop());
}

function prepareLocalRecovery() {
  state.localRecovery = null;
  $('localRecoveryNotice').classList.add('hidden');
  const key = localDraftKey();
  if (!key) return;
  try {
    const candidate = JSON.parse(window.localStorage.getItem(key) || 'null');
    if (
      !candidate
      || candidate.pdfSha256 !== state.activeDocument.pdfSha256
      || candidate.snapshot === state.historySnapshot
    ) {
      if (candidate?.snapshot === state.historySnapshot) removeLocalDraft();
      return;
    }
    state.localRecovery = candidate;
    $('localRecoveryTimestamp').textContent = `Sauvegardé le ${new Date(candidate.savedAt).toLocaleString('fr-FR')}`;
    $('localRecoveryNotice').classList.remove('hidden');
  } catch (_) {
    removeLocalDraft();
  }
}

function markDirty() {
  if (!state.activeDocument) return;
  const current = annotationHistorySnapshot();
  if (state.historySnapshot && current !== state.historySnapshot) {
    state.undoStack.push(state.historySnapshot);
    if (state.undoStack.length > HISTORY_LIMIT) state.undoStack.shift();
    state.redoStack = [];
  }
  state.historySnapshot = current;
  state.dirty = current !== state.savedSnapshot;
  updateDirtyVisual();
  updateHistoryControls();
  scheduleLocalDraft();
  updateJsonPreview();
}

function normalizedComparable(value) {
  return valueText(value).normalize('NFKC').replace(/\s+/g, ' ').trim().toLowerCase();
}

function inferDocumentTypeFromText(value) {
  const canonical = valueText(value).trim();
  if (DOCUMENT_TYPE_VALUES.has(canonical)) return canonical;
  const text = normalizedComparable(value)
    .normalize('NFD').replace(/[\u0300-\u036f]/g, '');
  if (/annulation.*commande/.test(text)) return 'order_cancellation';
  if (/confirmation.*commande|accuse.*commande/.test(text)) return 'order_confirmation';
  if (/demande.*(?:prix|offre)|request for quotation|\brfq\b/.test(text)) return 'request_for_quotation';
  if (/bon.*livraison|delivery note|packing list/.test(text)) return 'delivery_note';
  if (/avoir|credit note/.test(text)) return 'credit_note';
  if (/facture|invoice/.test(text)) return 'invoice';
  if (/devis|quotation|\boffre\b|\bquote\b/.test(text)) return 'quotation';
  if (/bon.*commande|purchase order|commande fournisseur/.test(text)) return 'purchase_order';
  if (/conditions generales|terms and conditions/.test(text)) return 'legal_terms';
  if (/contrat|contract|agreement/.test(text)) return 'contract';
  return '';
}

function normalizeSelectedValue(field, rawValue) {
  let value = String(rawValue || '').replace(/\s*\n\s*/g, ' ').replace(/\s+/g, ' ').trim();
  if (!value) return '';
  if (field.label === 'DOCUMENT_TYPE') return inferDocumentTypeFromText(value);
  if (field.label.endsWith('_SIREN') || field.label === 'SIREN') {
    const digits = value.replace(/\D/g, '');
    return digits.length === 9 ? digits : value;
  }
  if (field.label.endsWith('_SIRET') || field.label === 'SIRET') {
    const digits = value.replace(/\D/g, '');
    return digits.length === 14 ? digits : value;
  }
  if (field.label.endsWith('_VAT_NUMBER') || field.label === 'VAT_NUMBER') {
    const compact = value.replace(/[^A-Za-z0-9]/g, '').toUpperCase();
    return compact.length >= 10 ? compact : value;
  }
  return value;
}

function currentDocumentType() {
  const field = state.fields.find(item => item.label === 'DOCUMENT_TYPE');
  if (field) {
    const raw = field.status === 'CORRECTED' ? field.corrected_value : field.extracted_value;
    const normalized = normalizeSelectedValue(field, raw);
    if (normalized) return normalized;
  }
  return valueText(
    state.activeDocument?.extraction?.document?.type
      || state.activeDocument?.extraction?.document_type,
  ).trim();
}

function maskCompatibility(mask) {
  const reasons = [];
  const type = currentDocumentType();
  if (mask.documentType && type && mask.documentType !== type) reasons.push('type différent');
  if (state.pdf?.numPages && Number(mask.pageCount) !== state.pdf.numPages) {
    reasons.push('nombre de pages différent');
  }
  return reasons;
}

async function loadAnnotationMasks() {
  const payload = await api('/annotation-masks');
  state.annotationMasks = payload.items || [];
  renderAnnotationMasks();
}

function renderAnnotationMasks() {
  const select = $('annotationMaskSelect');
  if (!select) return;
  const previous = select.value;
  select.replaceChildren();
  const empty = document.createElement('option');
  empty.value = '';
  empty.textContent = state.annotationMasks.length
    ? 'Choisir un masque…'
    : 'Aucun masque disponible';
  select.appendChild(empty);
  const sorted = [...state.annotationMasks].sort((left, right) => {
    const compatible = Number(maskCompatibility(left).length > 0)
      - Number(maskCompatibility(right).length > 0);
    return compatible || String(left.name).localeCompare(String(right.name), 'fr');
  });
  for (const mask of sorted) {
    const reasons = maskCompatibility(mask);
    const option = document.createElement('option');
    option.value = mask.maskId;
    option.textContent = [
      reasons.length ? '⚠' : '✓',
      `${mask.name} · v${mask.version}`,
      mask.documentType || 'type libre',
      `${mask.fieldCount} champ${mask.fieldCount > 1 ? 's' : ''}`,
      `${mask.pageCount} page${mask.pageCount > 1 ? 's' : ''}`,
      reasons.length ? `(${reasons.join(', ')})` : '',
    ].filter(Boolean).join(' · ');
    select.appendChild(option);
  }
  if (state.annotationMasks.some(mask => mask.maskId === previous)) select.value = previous;
  $('applyAnnotationMaskButton').disabled = !select.value || !hasPermission('annotations.draft');
  renderMaskLibrary();
}

function renderMaskLibrary() {
  const container = $('maskLibrary');
  if (!container) return;
  container.replaceChildren();
  if (!state.annotationMasks.length) {
    const empty = document.createElement('div');
    empty.className = 'empty-panel';
    empty.innerHTML = '<h3>Aucun masque enregistré</h3><p>Ouvrez une annotation et enregistrez ses cadres d’en-tête ou de pied de page.</p>';
    container.appendChild(empty);
    return;
  }
  [...state.annotationMasks]
    .sort((left, right) => String(left.name).localeCompare(String(right.name), 'fr'))
    .forEach(mask => {
      const card = document.createElement('article');
      card.className = 'info-card mask-library-card';
      const title = document.createElement('h3');
      title.textContent = mask.name;
      const meta = document.createElement('div');
      meta.className = 'mask-library-meta';
      [
        `Version ${mask.version}`,
        mask.documentType || 'Type libre',
        `${mask.fieldCount} champ${mask.fieldCount > 1 ? 's' : ''}`,
        `${mask.pageCount} page${mask.pageCount > 1 ? 's' : ''}`,
      ].forEach(value => {
        const badge = document.createElement('span');
        badge.textContent = value;
        meta.appendChild(badge);
      });
      const action = document.createElement('button');
      action.type = 'button';
      action.className = 'button secondary compact';
      action.textContent = state.activeDocument ? 'Utiliser sur le document actif' : 'Ouvrir un document pour appliquer';
      action.disabled = !state.activeDocument;
      action.addEventListener('click', () => {
        activateSection('annotations');
        $('annotationMaskSelect').value = mask.maskId;
        $('applyAnnotationMaskButton').disabled = !hasPermission('annotations.draft');
        $('annotationMaskSelect').scrollIntoView({ behavior: 'smooth', block: 'center' });
      });
      card.append(title, meta, action);
      container.appendChild(card);
    });
}

async function saveCurrentAsAnnotationMask() {
  if (!state.activeDocument) return;
  const lineItemCount = state.fields.filter(field => fieldCompartment(field) === 'LINE_ITEMS').length;
  const positioned = state.fields.filter(field => (
    fieldCompartment(field) !== 'LINE_ITEMS'
    &&
    Number(field.evidence?.page) > 0
    && Array.isArray(field.evidence?.bbox)
    && field.evidence.bbox.length === 4
  ));
  if (!positioned.length) {
    return showMessage(
      $('annotationMaskMessage'),
      'Tracez au moins un cadre dans le PDF avant de créer un masque.',
      'error',
    );
  }
  const suggestedName = [
    currentDocumentType() || 'Commande',
    state.activeDocument.filename.replace(/\.pdf$/i, ''),
  ].join(' · ').slice(0, 100);
  const name = window.prompt('Nom du masque d’annotation', suggestedName);
  if (!name) return;
  const omitted = state.fields.length - lineItemCount - positioned.length;
  if (omitted && !window.confirm(
    `${omitted} champ(s) sans cadre PDF ne seront pas enregistrés dans le masque. Continuer ?`,
  )) return;
  showMessage($('annotationMaskMessage'), 'Enregistrement du masque…');
  try {
    const mask = await api('/annotation-masks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: name.trim(),
        sourceDocumentId: state.activeDocument.documentId,
        documentType: currentDocumentType(),
        fieldAnnotations: positioned,
      }),
    });
    await loadAnnotationMasks();
    $('annotationMaskSelect').value = mask.maskId;
    renderAnnotationMasks();
    $('annotationMaskSelect').value = mask.maskId;
    $('applyAnnotationMaskButton').disabled = false;
    showMessage(
      $('annotationMaskMessage'),
      `Masque « ${mask.name} » v${mask.version} enregistré avec ${mask.fieldCount} champ(s) d’en-tête/pied. `
      + `${lineItemCount} champ(s) de ligne exclus.`,
      'success',
    );
  } catch (error) {
    showMessage($('annotationMaskMessage'), error.message, 'error');
  }
}

async function applySelectedAnnotationMask() {
  const maskId = $('annotationMaskSelect').value;
  const mask = state.annotationMasks.find(item => item.maskId === maskId);
  if (!state.activeDocument || !mask) return;
  const reasons = maskCompatibility(mask);
  const warning = reasons.length
    ? `\nAttention : ${reasons.join(', ')}. Les cadres devront être contrôlés.`
    : '';
  if (!window.confirm(
    `Appliquer le masque « ${mask.name} » v${mask.version} ?\n`
    + `Les en-têtes et pieds actuels seront remplacés par ${mask.fieldCount} champs non vérifiés. `
    + 'Les lignes de commande relues par JIN seront conservées.'
    + warning,
  )) return;
  showMessage($('annotationMaskMessage'), 'Application du masque et relecture des zones…');
  $('applyAnnotationMaskButton').disabled = true;
  try {
    const result = await api(
      `/documents/${encodeURIComponent(state.activeDocument.documentId)}`
      + `/annotation-masks/${encodeURIComponent(maskId)}/apply`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' },
    );
    if (!result.fields?.length) throw new Error('Aucun champ du masque ne peut être appliqué à ce PDF.');
    const currentLineItems = state.fields
      .filter(field => fieldCompartment(field) === 'LINE_ITEMS')
      .map(field => structuredClone(field));
    const maskFields = result.fields.map(item => {
      const field = structuredClone(item);
      const normalized = normalizeSelectedValue(field, field.extracted_value);
      if (normalized) field.extracted_value = normalized;
      field.status = 'UNREVIEWED';
      field.corrected_value = null;
      return field;
    });
    state.fields = lineItemTools.compact(
      lineItemTools.deduplicate([...maskFields, ...currentLineItems]),
    );
    state.selectedField = 0;
    clearMultiFieldSelection();
    markDirty();
    renderFields();
    await selectField(0);
    const translationCount = Number(result.alignment?.translatedFieldCount || 0);
    const alignmentDetails = translationCount
      ? ` ${translationCount} cadre(s) recalé(s) automatiquement par ancres textuelles.`
      : '';
    const details = result.warnings?.length ? ` ${result.warnings.join(' ')}` : '';
    showMessage(
      $('annotationMaskMessage'),
      `${result.appliedFieldCount} champ(s) relus.${alignmentDetails} Vérifiez chaque valeur avant validation.${details}`,
      result.warnings?.length ? 'error' : 'success',
    );
  } catch (error) {
    showMessage($('annotationMaskMessage'), error.message, 'error');
  } finally {
    $('applyAnnotationMaskButton').disabled = !$('annotationMaskSelect').value;
  }
}

function populateDocumentTypeSelect(select, other, currentValue) {
  select.replaceChildren();
  for (const [value, name] of DOCUMENT_TYPE_OPTIONS) {
    const option = document.createElement('option');
    option.value = value;
    option.textContent = name;
    select.appendChild(option);
  }
  const current = valueText(currentValue).trim();
  if (DOCUMENT_TYPE_VALUES.has(current)) {
    select.value = current;
    other.value = '';
    other.classList.add('hidden');
  } else {
    select.value = '__other__';
    other.value = current;
    other.classList.remove('hidden');
  }
}

function populateLabelSelect(select, current, fieldIndex) {
  const currentLineIndex = fieldLineIndex(state.fields[fieldIndex]);
  select.replaceChildren();
  for (const field of state.catalog) {
    if (field.selectable === false && field.label !== current) continue;
    const option = document.createElement('option');
    option.value = field.label;
    option.textContent = field.name;
    option.selected = field.label === current;
    option.disabled = field.label !== current
      && duplicateLabelExists(field.label, fieldIndex, currentLineIndex);
    select.appendChild(option);
  }
}

function fieldMovementScope(field) {
  const compartment = fieldCompartment(field);
  if (compartment !== 'LINE_ITEMS') return `${compartment}:${fieldBusinessGroup(field)}`;
  const lineIndex = fieldLineIndex(field);
  return `LINE_ITEMS:${lineIndex >= 0 ? lineIndex : 'unindexed'}`;
}

function selectedFieldObjects() {
  const currentFields = new Set(state.fields);
  [...state.multiSelectedFields].forEach(field => {
    if (!currentFields.has(field)) state.multiSelectedFields.delete(field);
  });
  return state.fields.filter(field => state.multiSelectedFields.has(field));
}

function movementSelectionFor(index) {
  const field = state.fields[index];
  if (!field) return [];
  const selected = selectedFieldObjects();
  return state.multiSelectedFields.has(field) && selected.length ? selected : [field];
}

function canMoveField(index, direction) {
  return fieldSelectionTools.canMove(
    state.fields,
    movementSelectionFor(index),
    direction,
    fieldMovementScope,
  );
}

function updateFieldSelectionControls() {
  const selected = selectedFieldObjects();
  const count = selected.length;
  $('fieldSelectionSummary').textContent = count
    ? `${count} champ${count > 1 ? 's' : ''} sélectionné${count > 1 ? 's' : ''}`
    : 'Aucun champ sélectionné';
  $('moveFieldSelectionUpButton').disabled = !editableAnnotation()
    || !fieldSelectionTools.canMove(state.fields, selected, -1, fieldMovementScope);
  $('moveFieldSelectionDownButton').disabled = !editableAnnotation()
    || !fieldSelectionTools.canMove(state.fields, selected, 1, fieldMovementScope);
  $('clearFieldSelectionButton').disabled = count === 0;
}

function moveFieldObjects(fields, direction) {
  if (!fields.length) return false;
  const activeField = state.fields[state.selectedField];
  const result = fieldSelectionTools.move(
    state.fields,
    fields,
    direction,
    fieldMovementScope,
  );
  if (!result.moved) return false;
  state.fields = result.fields;
  state.selectedField = activeField ? state.fields.indexOf(activeField) : -1;
  markDirty();
  renderFields();
  const scrollIndex = state.selectedField >= 0
    ? state.selectedField
    : state.fields.indexOf(fields[0]);
  fieldList.querySelector(`[data-index="${scrollIndex}"]`)?.scrollIntoView({
    behavior: 'smooth', block: 'center',
  });
  return true;
}

function moveField(index, direction) {
  moveFieldObjects(movementSelectionFor(index), direction);
}

function moveSelectedFields(direction) {
  const selected = selectedFieldObjects();
  if (!selected.length) return;
  moveFieldObjects(selected, direction);
}

function fieldNeedsAttention(field, index, trainingProblemIndexes = new Set()) {
  if (trainingProblemIndexes.has(index)) return true;
  if (['UNREVIEWED', 'ABSENT', 'AMBIGUOUS'].includes(field.status)) return true;
  if (field.status === 'CONFIRMED' && !valueText(field.extracted_value).trim()) return true;
  return field.status === 'CORRECTED' && !valueText(field.corrected_value).trim();
}

function createBusinessGroupHeader(group, count) {
  const header = document.createElement('div');
  header.className = 'business-group-header';
  const title = document.createElement('strong');
  title.textContent = businessGroupName(group);
  const summary = document.createElement('span');
  summary.textContent = `${count} champ${count > 1 ? 's' : ''}`;
  header.append(title, summary);
  return header;
}

function renderBusinessGroupNav(trainingProblemIndexes) {
  const container = $('businessGroupNav');
  const groups = new Map();
  state.fields.forEach((field, index) => {
    const group = fieldBusinessGroup(field);
    if (!groups.has(group)) groups.set(group, { total: 0, reviewed: 0, problems: 0 });
    const stats = groups.get(group);
    stats.total += 1;
    if (field.status !== 'UNREVIEWED') stats.reviewed += 1;
    if (fieldNeedsAttention(field, index, trainingProblemIndexes)) stats.problems += 1;
  });
  container.replaceChildren();
  const choices = [
    ['ALL', 'Toute la commande', {
      total: state.fields.length,
      reviewed: state.fields.filter(field => field.status !== 'UNREVIEWED').length,
      problems: state.fields.filter((field, index) => fieldNeedsAttention(field, index, trainingProblemIndexes)).length,
    }],
    ...[...groups.entries()]
      .sort((left, right) => (BUSINESS_GROUP_RANK.get(left[0]) ?? 99) - (BUSINESS_GROUP_RANK.get(right[0]) ?? 99))
      .map(([group, stats]) => [group, businessGroupName(group), stats]),
  ];
  choices.forEach(([group, name, stats]) => {
    const button = document.createElement('button');
    button.type = 'button';
    button.className = `business-group-button ${state.businessGroup === group ? 'active' : ''}`.trim();
    const title = document.createElement('strong');
    title.textContent = name;
    const progress = document.createElement('span');
    progress.textContent = `${stats.reviewed}/${stats.total} vérifiés${stats.problems ? ` · ${stats.problems} à revoir` : ''}`;
    button.append(title, progress);
    button.addEventListener('click', () => {
      state.businessGroup = group;
      state.annotationCompartment = 'ALL';
      $('annotationCompartmentFilter').value = 'ALL';
      renderFields();
      const first = state.fields.findIndex(field => group === 'ALL' || fieldBusinessGroup(field) === group);
      if (first >= 0) selectField(first);
    });
    container.appendChild(button);
  });
}

function addSpecificLineItemField(lineIndex, label) {
  if (state.fields.some(field => fieldLineIndex(field) === lineIndex && field.label === label)) return;
  const field = lineItemTools.createField(label, lineIndex);
  const lastLineField = state.fields.reduce(
    (last, candidate, index) => fieldLineIndex(candidate) === lineIndex ? index : last,
    -1,
  );
  state.fields.splice(lastLineField + 1, 0, field);
  state.selectedField = state.fields.indexOf(field);
  markDirty();
  renderFields();
  selectField(state.selectedField);
}

function lineStatusName(status) {
  return {
    UNREVIEWED: 'À vérifier',
    CONFIRMED: 'Correct',
    CORRECTED: 'Corrigé',
    ABSENT: 'Absent',
    AMBIGUOUS: 'Ambigu',
  }[status] || status;
}

function createLineItemsTable(editable, trainingProblemIndexes) {
  const shell = document.createElement('section');
  shell.className = 'line-items-table-shell';
  const heading = document.createElement('div');
  heading.className = 'line-items-table-heading';
  const text = document.createElement('div');
  const title = document.createElement('strong');
  title.textContent = 'Tableau des lignes de commande';
  const hint = document.createElement('p');
  hint.textContent = 'Cliquez sur une cellule pour afficher son cadre et son inspecteur.';
  text.append(title, hint);
  const add = document.createElement('button');
  add.type = 'button';
  add.className = 'button primary compact';
  add.textContent = '+ Ligne';
  add.disabled = !editable;
  add.addEventListener('click', addLineItem);
  heading.append(text, add);

  const table = document.createElement('table');
  table.className = 'line-items-table';
  const head = document.createElement('thead');
  const headRow = document.createElement('tr');
  ['Ligne', ...lineItemTools.FIELD_ORDER.map(catalogName), 'Actions'].forEach(name => {
    const cell = document.createElement('th');
    cell.textContent = name;
    headRow.appendChild(cell);
  });
  head.appendChild(headRow);
  const body = document.createElement('tbody');
  lineItemTools.indices(state.fields).forEach(lineIndex => {
    const row = document.createElement('tr');
    const number = document.createElement('td');
    number.className = 'line-number-cell';
    number.textContent = String(lineIndex + 1);
    row.appendChild(number);
    lineItemTools.FIELD_ORDER.forEach(label => {
      const cell = document.createElement('td');
      const fieldIndex = state.fields.findIndex(field => (
        fieldLineIndex(field) === lineIndex && field.label === label
      ));
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'line-item-cell';
      if (fieldIndex >= 0) {
        const field = state.fields[fieldIndex];
        button.dataset.fieldIndex = String(fieldIndex);
        button.classList.toggle('selected', fieldIndex === state.selectedField);
        button.classList.toggle('problem', fieldNeedsAttention(field, fieldIndex, trainingProblemIndexes));
        const value = document.createElement('span');
        value.className = 'line-item-cell-value';
        value.textContent = valueText(effectiveValue(field)) || '—';
        value.title = value.textContent;
        const status = document.createElement('span');
        status.className = 'line-item-cell-status';
        status.textContent = lineStatusName(field.status);
        button.append(value, status);
        button.addEventListener('click', () => revealValidationField(fieldIndex));
      } else {
        button.classList.add('missing');
        button.textContent = '+ Ajouter';
        button.disabled = !editable;
        button.addEventListener('click', () => addSpecificLineItemField(lineIndex, label));
      }
      cell.appendChild(button);
      row.appendChild(cell);
    });
    const actions = document.createElement('td');
    actions.className = 'line-row-actions';
    const remove = document.createElement('button');
    remove.type = 'button';
    remove.className = 'button danger compact';
    remove.textContent = 'Retirer';
    remove.disabled = !editable;
    remove.addEventListener('click', () => removeLineItem(lineIndex));
    actions.appendChild(remove);
    row.appendChild(actions);
    body.appendChild(row);
  });
  table.append(head, body);
  shell.append(heading, table);
  return shell;
}

function renderFields() {
  const editable = editableAnnotation();
  const trainingProblemIndexes = new Set(
    annotationTrainingIssues(state.fields)
      .flatMap(issue => [issue.fieldIndex, issue.otherFieldIndex])
      .filter(index => Number.isInteger(index)),
  );
  annotationWorkspace.classList.toggle('review-mode', state.workspaceMode === 'REVIEW');
  $('reviewTools').classList.toggle('hidden', state.workspaceMode !== 'REVIEW');
  fieldList.replaceChildren();
  const renderedCompartments = new Set();
  const renderedGroups = new Set();
  const rank = { HEADER: 0, FOOTER: 1, LINE_ITEMS: 2 };
  const counts = state.fields.reduce((result, field) => {
    const compartment = fieldCompartment(field);
    result[compartment] = (result[compartment] || 0) + 1;
    return result;
  }, {});
  const groupCounts = state.fields.reduce((result, field) => {
    const group = fieldBusinessGroup(field);
    result[group] = (result[group] || 0) + 1;
    return result;
  }, {});
  renderBusinessGroupNav(trainingProblemIndexes);
  const visibleIndexes = state.fields
    .map((_, index) => index)
    .filter(index => (
      (state.annotationCompartment === 'ALL'
        || fieldCompartment(state.fields[index]) === state.annotationCompartment)
      && (state.businessGroup === 'ALL'
        || fieldBusinessGroup(state.fields[index]) === state.businessGroup)
      && (!state.problemsOnly
        || fieldNeedsAttention(state.fields[index], index, trainingProblemIndexes))
    ))
    .sort((left, right) => (
      rank[fieldCompartment(state.fields[left])] - rank[fieldCompartment(state.fields[right])]
      || (BUSINESS_GROUP_RANK.get(fieldBusinessGroup(state.fields[left])) ?? 99)
        - (BUSINESS_GROUP_RANK.get(fieldBusinessGroup(state.fields[right])) ?? 99)
      || left - right
    ));
  $('annotationCompartmentSummary').textContent = state.annotationCompartment === 'ALL'
    ? `${counts.HEADER || 0} en-tête · ${counts.LINE_ITEMS || 0} ligne · ${counts.FOOTER || 0} pied de page`
    : `${visibleIndexes.length} champ${visibleIndexes.length > 1 ? 's' : ''} affiché${visibleIndexes.length > 1 ? 's' : ''}`;
  visibleIndexes.forEach(index => {
    const field = state.fields[index];
    const compartment = fieldCompartment(field);
    if (!renderedCompartments.has(compartment)) {
      fieldList.appendChild(createCompartmentHeader(compartment, counts[compartment] || 0));
      renderedCompartments.add(compartment);
      if (compartment === 'LINE_ITEMS') {
        fieldList.appendChild(createLineItemsTable(editable, trainingProblemIndexes));
      }
    }
    const lineIndex = fieldLineIndex(field);
    const group = fieldBusinessGroup(field);
    if (lineIndex < 0 && !renderedGroups.has(group)) {
      fieldList.appendChild(createBusinessGroupHeader(group, groupCounts[group] || 0));
      renderedGroups.add(group);
    }
    const node = $('fieldTemplate').content.firstElementChild.cloneNode(true);
    node.dataset.index = String(index);
    node.dataset.lineIndex = lineIndex >= 0 ? String(lineIndex) : '';
    node.classList.toggle('line-item-field', lineIndex >= 0);
    node.classList.toggle('selected', index === state.selectedField);
    node.classList.toggle('multi-selected', state.multiSelectedFields.has(field));
    node.classList.toggle('reviewed', ['CONFIRMED', 'CORRECTED'].includes(field.status));
    node.classList.toggle(
      'problem',
      state.workspaceMode === 'REVIEW'
        ? fieldNeedsAttention(field, index, trainingProblemIndexes)
        : ['ABSENT', 'AMBIGUOUS'].includes(field.status) || trainingProblemIndexes.has(index),
    );
    const label = node.querySelector('.field-label');
    const lineBadge = node.querySelector('.line-item-badge');
    lineBadge.classList.toggle('hidden', lineIndex < 0);
    lineBadge.textContent = lineIndex >= 0
      ? `Ligne ${lineIndex + 1} · index JSON ${lineIndex}`
      : '';
    populateLabelSelect(label, field.label, index);
    const helper = node.querySelector('.field-helper');
    const help = node.querySelector('.field-help');
    const example = node.querySelector('.field-example-value');
    help.textContent = catalogHelp(field.label);
    example.textContent = catalogExample(field.label);
    helper.open = index === state.selectedField;
    helper.addEventListener('click', event => event.stopPropagation());
    const path = node.querySelector('.field-path');
    const status = node.querySelector('.field-status');
    const extracted = node.querySelector('.extracted-value');
    const corrected = node.querySelector('.corrected-value');
    const documentType = node.querySelector('.document-type-select');
    const documentTypeOther = node.querySelector('.document-type-other');
    const compactValue = node.querySelector('.field-compact-value');
    const multiSelect = node.querySelector('.field-multi-select');
    const dragHandle = node.querySelector('.field-drag-handle');
    const moveUp = node.querySelector('.move-field-up');
    const moveDown = node.querySelector('.move-field-down');
    const remove = node.querySelector('.delete-field');
    const page = node.querySelector('.evidence-page');
    const bbox = node.querySelector('.evidence-bbox');
    const comment = node.querySelector('.field-comment');
    path.value = field.path;
    status.value = field.status;
    extracted.value = valueText(field.extracted_value);
    corrected.value = valueText(field.corrected_value);
    compactValue.textContent = valueText(effectiveValue(field)) || 'Aucune valeur';
    compactValue.title = compactValue.textContent;
    const isDocumentType = field.label === 'DOCUMENT_TYPE';
    corrected.classList.toggle('hidden', isDocumentType);
    documentType.classList.toggle('hidden', !isDocumentType);
    if (isDocumentType) populateDocumentTypeSelect(
      documentType,
      documentTypeOther,
      field.corrected_value ?? field.extracted_value,
    );
    else documentTypeOther.classList.add('hidden');
    page.value = field.evidence?.page || '';
    bbox.value = Array.isArray(field.evidence?.bbox) ? field.evidence.bbox.join(',') : '';
    comment.value = field.comment || '';
    multiSelect.checked = state.multiSelectedFields.has(field);
    label.disabled = !editable;
    path.disabled = !editable;
    status.disabled = !editable;
    corrected.disabled = !editable || field.status !== 'CORRECTED';
    documentType.disabled = !editable || field.status !== 'CORRECTED';
    documentTypeOther.disabled = !editable || field.status !== 'CORRECTED';
    multiSelect.disabled = !editable;
    moveUp.disabled = !editable || !canMoveField(index, -1);
    moveDown.disabled = !editable || !canMoveField(index, 1);
    remove.disabled = !editable;
    page.disabled = !editable;
    bbox.disabled = !editable;
    comment.disabled = !editable;
    node.addEventListener('click', () => selectField(index));
    dragHandle.draggable = editable && lineIndex < 0;
    dragHandle.classList.toggle('hidden', lineIndex >= 0 || !editable);
    dragHandle.addEventListener('click', event => event.stopPropagation());
    dragHandle.addEventListener('dragstart', event => {
      event.stopPropagation();
      const selected = movementSelectionFor(index)
        .filter(candidate => fieldMovementScope(candidate) === fieldMovementScope(field));
      state.draggedFields = selected.length ? selected : [field];
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('text/plain', field.path);
      node.classList.add('dragging');
    });
    dragHandle.addEventListener('dragend', () => {
      state.draggedFields = [];
      fieldList.querySelectorAll('.dragging, .drag-target-before, .drag-target-after').forEach(item => {
        item.classList.remove('dragging', 'drag-target-before', 'drag-target-after');
      });
    });
    node.addEventListener('dragover', event => {
      if (
        !state.draggedFields.length
        || state.draggedFields.includes(field)
        || state.draggedFields.some(candidate => fieldMovementScope(candidate) !== fieldMovementScope(field))
      ) return;
      event.preventDefault();
      const before = event.clientY < node.getBoundingClientRect().top + node.offsetHeight / 2;
      node.classList.toggle('drag-target-before', before);
      node.classList.toggle('drag-target-after', !before);
    });
    node.addEventListener('dragleave', () => {
      node.classList.remove('drag-target-before', 'drag-target-after');
    });
    node.addEventListener('drop', event => {
      event.preventDefault();
      const before = event.clientY < node.getBoundingClientRect().top + node.offsetHeight / 2;
      const activeField = state.fields[state.selectedField];
      const result = fieldSelectionTools.moveTo(
        state.fields,
        state.draggedFields,
        field,
        before ? 'before' : 'after',
        fieldMovementScope,
      );
      state.draggedFields = [];
      if (!result.moved) return renderFields();
      state.fields = result.fields;
      state.selectedField = state.fields.indexOf(activeField);
      markDirty();
      renderFields();
    });
    multiSelect.addEventListener('click', event => event.stopPropagation());
    multiSelect.addEventListener('change', event => {
      if (event.target.checked) state.multiSelectedFields.add(field);
      else state.multiSelectedFields.delete(field);
      state.selectedField = state.fields.indexOf(field);
      renderFields();
      selectField(state.selectedField);
    });
    label.addEventListener('change', event => {
      const nextLabel = event.target.value;
      if (duplicateLabelExists(nextLabel, index, lineIndex)) {
        showMessage(
          $('annotationMessage'),
          lineIndex >= 0
            ? `Ce champ existe déjà dans la ligne de commande ${lineIndex + 1}.`
            : 'Ce champ existe déjà dans l’annotation.',
          'error',
        );
        event.target.value = field.label;
        return;
      }
      field.label = nextLabel;
      field.path = availableCanonicalPath(field.label, field.path, index);
      compactLineItemIndexes();
      markDirty();
      renderFields();
    });
    const originalPath = field.path;
    path.addEventListener('input', event => { field.path = event.target.value; markDirty(); });
    path.addEventListener('change', () => {
      const proposedLineIndex = fieldLineIndex(field);
      const duplicatePath = state.fields.some((candidate, candidateIndex) => (
        candidateIndex !== index && candidate.path === field.path
      ));
      if (duplicatePath || duplicateLabelExists(field.label, index, proposedLineIndex)) {
        field.path = originalPath;
        showMessage(
          $('annotationMessage'),
          duplicatePath
            ? 'Ce chemin JSON est déjà utilisé par un autre champ.'
            : 'Ce champ existe déjà à cet emplacement.',
          'error',
        );
        renderFields();
        return;
      }
      compactLineItemIndexes(field);
      renderFields();
    });
    status.addEventListener('change', event => {
      field.status = event.target.value;
      if (isDocumentType && field.status === 'CORRECTED' && !field.corrected_value) {
        field.corrected_value = documentType.value === '__other__'
          ? documentTypeOther.value
          : documentType.value;
      }
      corrected.disabled = !editable || field.status !== 'CORRECTED';
      documentType.disabled = !editable || field.status !== 'CORRECTED';
      documentTypeOther.disabled = !editable || field.status !== 'CORRECTED';
      renderProgress();
      node.classList.toggle('reviewed', ['CONFIRMED', 'CORRECTED'].includes(field.status));
      node.classList.toggle('problem', ['ABSENT', 'AMBIGUOUS'].includes(field.status));
      markDirty();
    });
    corrected.addEventListener('input', event => { field.corrected_value = event.target.value; markDirty(); });
    documentType.addEventListener('change', event => {
      const custom = event.target.value === '__other__';
      documentTypeOther.classList.toggle('hidden', !custom);
      field.corrected_value = custom ? documentTypeOther.value : event.target.value;
      markDirty();
      if (custom) documentTypeOther.focus();
    });
    documentTypeOther.addEventListener('input', event => {
      field.corrected_value = event.target.value;
      markDirty();
    });
    page.addEventListener('input', () => updateEvidence(field, page.value, bbox.value));
    bbox.addEventListener('input', () => updateEvidence(field, page.value, bbox.value));
    comment.addEventListener('input', event => { field.comment = event.target.value; markDirty(); });
    moveUp.addEventListener('click', event => {
      event.stopPropagation();
      moveField(index, -1);
    });
    moveDown.addEventListener('click', event => {
      event.stopPropagation();
      moveField(index, 1);
    });
    remove.addEventListener('click', event => {
      event.stopPropagation();
      removeField(index);
    });
    fieldList.appendChild(node);
  });
  if (!visibleIndexes.length) {
    const empty = document.createElement('div');
    empty.className = 'field-filter-empty';
    empty.innerHTML = state.problemsOnly
      ? '<strong>Aucun problème dans cette vue.</strong><span>Désactivez le filtre ou choisissez une autre section métier.</span>'
      : '<strong>Aucun champ dans cette vue.</strong><span>Choisissez une autre section ou ajoutez un champ.</span>';
    fieldList.appendChild(empty);
  }
  updateFieldSelectionControls();
  renderProgress();
  drawAnnotations();
  updateJsonPreview();
}

async function selectField(index) {
  if (index < 0 || index >= state.fields.length) return;
  state.selectedField = index;
  fieldList.querySelectorAll('.field-card').forEach(item => {
    const selected = Number(item.dataset.index) === index;
    item.classList.toggle('selected', selected);
    item.querySelector('.field-helper').open = selected;
  });
  fieldList.querySelectorAll('.line-item-cell[data-field-index]').forEach(item => {
    item.classList.toggle('selected', Number(item.dataset.fieldIndex) === index);
  });
  const activeCard = fieldList.querySelector(`.field-card[data-index="${index}"]`);
  if (activeCard && fieldLineIndex(state.fields[index]) >= 0) {
    activeCard.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
  const targetPage = Number(state.fields[index].evidence?.page || 0);
  if (state.pdf && targetPage > 0 && targetPage <= state.pdf.numPages && targetPage !== state.page) {
    state.page = targetPage;
    await renderPdfPage();
  } else {
    drawAnnotations();
  }
}

function removeField(index) {
  if (state.fields.length <= 1) {
    return showMessage($('annotationMessage'), 'Une annotation doit conserver au moins un champ.', 'error');
  }
  const field = state.fields[index];
  const meaningful = field.status !== 'UNREVIEWED' || field.corrected_value || field.comment;
  if (meaningful && !window.confirm(`Retirer le champ « ${catalogName(field.label)} » ?`)) return;
  clearMultiFieldSelection();
  state.fields.splice(index, 1);
  compactLineItemIndexes();
  state.selectedField = Math.min(index, state.fields.length - 1);
  markDirty();
  renderFields();
}

function updateEvidence(field, pageValue, bboxValue) {
  const box = String(bboxValue || '').split(',').map(value => Number(value.trim()));
  if (box.length === 4 && box.every(Number.isFinite) && Number(pageValue) > 0) {
    field.evidence = { page: Number(pageValue), bbox: box };
  } else {
    field.evidence = null;
  }
  markDirty();
  drawAnnotations();
}

function renderProgress() {
  const reviewed = state.fields.filter(field => field.status !== 'UNREVIEWED').length;
  const corrected = state.fields.filter(field => field.status === 'CORRECTED').length;
  const absent = state.fields.filter(field => field.status === 'ABSENT').length;
  const suffix = [
    corrected ? `${corrected} corrigé${corrected > 1 ? 's' : ''}` : '',
    absent ? `${absent} absent${absent > 1 ? 's' : ''}` : '',
  ].filter(Boolean).join(' · ');
  $('reviewProgress').textContent = `${reviewed}/${state.fields.length} champs vérifiés${suffix ? ` · ${suffix}` : ''}`;
  updateJsonPreview();
}

async function loadPdf(documentId) {
  if (state.pdfUrl) URL.revokeObjectURL(state.pdfUrl);
  const response = await api(`/documents/${encodeURIComponent(documentId)}/pdf`);
  const blob = await response.blob();
  state.pdfUrl = URL.createObjectURL(blob);
  state.pdf = await pdfjsLib.getDocument(state.pdfUrl).promise;
  state.page = 1;
  state.zoom = 1;
  state.pageTextItems = [];
  $('pageCount').textContent = String(state.pdf.numPages);
  await renderPdfPage();
}

async function renderPdfPage() {
  if (!state.pdf) return;
  if (state.rendering) {
    state.pendingRender = true;
    return new Promise((resolve, reject) => {
      state.pendingRenderWaiters.push({ resolve, reject });
    });
  }
  state.rendering = true;
  try {
    const page = await state.pdf.getPage(state.page);
    const base = page.getViewport({ scale: 1 });
    const available = Math.max(360, $('pdfCanvasWrap').clientWidth - 40);
    const fitScale = Math.min(1.7, Math.max(.7, available / base.width));
    const scale = fitScale * state.zoom;
    const viewport = page.getViewport({ scale });
    const context = pdfCanvas.getContext('2d');
    const width = Math.max(1, Math.round(viewport.width));
    const height = Math.max(1, Math.round(viewport.height));
    pdfCanvas.width = width;
    pdfCanvas.height = height;
    annotationCanvas.width = width;
    annotationCanvas.height = height;
    canvasStage.style.width = `${width}px`;
    canvasStage.style.height = `${height}px`;
    await page.render({ canvasContext: context, viewport }).promise;
    const textContent = await page.getTextContent();
    state.pageTextItems = textContent.items
      .filter(item => String(item.str || '').trim())
      .map(item => {
        const transform = pdfjsLib.Util.transform(viewport.transform, item.transform);
        const itemHeight = Math.max(4, Math.hypot(transform[2], transform[3]));
        const itemWidth = Math.max(2, Number(item.width || 0) * scale);
        return {
          text: String(item.str).trim(),
          x0: transform[4],
          y0: transform[5] - itemHeight,
          x1: transform[4] + itemWidth,
          y1: transform[5] + itemHeight * .2,
        };
      });
    $('currentPage').textContent = String(state.page);
    $('zoomLevel').textContent = `${Math.round(state.zoom * 100)} %`;
    drawAnnotations();
  } finally {
    state.rendering = false;
    if (state.pendingRender) {
      state.pendingRender = false;
      const waiters = state.pendingRenderWaiters.splice(0);
      window.setTimeout(() => {
        renderPdfPage().then(
          () => waiters.forEach(waiter => waiter.resolve()),
          error => waiters.forEach(waiter => waiter.reject(error)),
        );
      }, 0);
    }
  }
}

async function setZoom(value) {
  state.zoom = Math.max(MIN_ZOOM, Math.min(MAX_ZOOM, Math.round(value * 100) / 100));
  await renderPdfPage();
}

async function focusSelectedField() {
  const field = state.fields[state.selectedField];
  if (!field?.evidence?.bbox) {
    return showMessage($('annotationMessage'), 'Ce champ ne possède pas encore de zone PDF.', 'error');
  }
  const page = Number(field.evidence.page || 0);
  if (page && page !== state.page) state.page = page;
  if (state.zoom < 2) state.zoom = 2;
  await renderPdfPage();
  const [x0, y0, x1, y1] = field.evidence.bbox;
  const wrap = $('pdfCanvasWrap');
  const centerX = canvasStage.offsetLeft + (x0 + x1) / 2000 * annotationCanvas.width;
  const centerY = canvasStage.offsetTop + (y0 + y1) / 2000 * annotationCanvas.height;
  wrap.scrollTo({
    left: Math.max(0, centerX - wrap.clientWidth / 2),
    top: Math.max(0, centerY - wrap.clientHeight / 2),
    behavior: 'smooth',
  });
}

function drawAnnotations(preview = null) {
  const context = annotationCanvas.getContext('2d');
  context.clearRect(0, 0, annotationCanvas.width, annotationCanvas.height);
  state.fields.forEach((field, index) => {
    if (!state.showOtherAnnotations && index !== state.selectedField) return;
    if (Number(field.evidence?.page) !== state.page || !field.evidence?.bbox) return;
    const [x0, y0, x1, y1] = field.evidence.bbox;
    context.strokeStyle = index === state.selectedField ? '#2356d8' : '#0b8c65';
    context.lineWidth = index === state.selectedField ? 3 : 1.5;
    context.fillStyle = index === state.selectedField ? 'rgba(35,86,216,.12)' : 'rgba(11,140,101,.08)';
    const x = x0 / 1000 * annotationCanvas.width;
    const y = y0 / 1000 * annotationCanvas.height;
    const width = (x1 - x0) / 1000 * annotationCanvas.width;
    const height = (y1 - y0) / 1000 * annotationCanvas.height;
    context.fillRect(x, y, width, height);
    context.strokeRect(x, y, width, height);
    if (index === state.selectedField) {
      context.fillStyle = '#2356d8';
      for (const [handleX, handleY] of [[x, y], [x + width, y], [x, y + height], [x + width, y + height]]) {
        context.beginPath();
        context.arc(handleX, handleY, 4, 0, Math.PI * 2);
        context.fill();
      }
    }
    context.fillStyle = index === state.selectedField ? '#2356d8' : '#0b8c65';
    context.font = '11px sans-serif';
    context.fillText(fieldDisplayName(field), x + 3, Math.max(11, y - 3));
  });
  if (preview) {
    context.strokeStyle = '#e35d10';
    context.lineWidth = 2;
    context.setLineDash([5, 4]);
    context.strokeRect(preview.x, preview.y, preview.width, preview.height);
    context.setLineDash([]);
  }
}

let drawStart = null;

function canvasPoint(event) {
  const rect = annotationCanvas.getBoundingClientRect();
  return {
    x: (event.clientX - rect.left) * annotationCanvas.width / rect.width,
    y: (event.clientY - rect.top) * annotationCanvas.height / rect.height,
  };
}

function selectedPageText(box) {
  const [x0, y0, x1, y1] = box;
  const selected = state.pageTextItems.filter(item => {
    const overlapX = Math.max(0, Math.min(x1, item.x1) - Math.max(x0, item.x0));
    const overlapY = Math.max(0, Math.min(y1, item.y1) - Math.max(y0, item.y0));
    const area = Math.max(1, (item.x1 - item.x0) * (item.y1 - item.y0));
    return overlapX * overlapY / area >= .2
      || ((item.x0 + item.x1) / 2 >= x0 && (item.x0 + item.x1) / 2 <= x1
        && (item.y0 + item.y1) / 2 >= y0 && (item.y0 + item.y1) / 2 <= y1);
  }).sort((left, right) => left.y0 - right.y0 || left.x0 - right.x0);
  const lines = [];
  for (const item of selected) {
    const center = (item.y0 + item.y1) / 2;
    let line = lines.find(candidate => Math.abs(candidate.center - center) <= Math.max(4, (item.y1 - item.y0) * .65));
    if (!line) {
      line = { center, items: [] };
      lines.push(line);
    }
    line.items.push(item);
  }
  return lines
    .sort((left, right) => left.center - right.center)
    .map(line => line.items.sort((left, right) => left.x0 - right.x0).map(item => item.text).join(' '))
    .join('\n').trim();
}

async function updateFieldFromRegion(fieldIndex, canvasBox, normalizedBox) {
  const field = state.fields[fieldIndex];
  const documentId = state.activeDocument?.documentId;
  const requestId = ++state.regionRequest;
  if (!field || !documentId) return;
  const localText = selectedPageText(canvasBox);
  let text = localText;
  let source = localText ? 'pdf.js' : 'none';
  showMessage($('annotationMessage'), 'Lecture de la zone en cours…');
  try {
    const result = await api(`/documents/${encodeURIComponent(documentId)}/region-text`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ page: state.page, bbox: normalizedBox }),
    });
    if (state.activeDocument?.documentId !== documentId || state.regionRequest !== requestId) return;
    if (result.text) {
      text = result.text;
      source = result.source || 'zone PDF';
    }
  } catch (error) {
    if (!localText) {
      showMessage($('annotationMessage'), `Zone mémorisée, mais sa lecture a échoué : ${error.message}`, 'error');
      return;
    }
  }
  if (state.fields[fieldIndex] !== field || state.regionRequest !== requestId) return;
  const value = normalizeSelectedValue(field, text);
  if (!value) {
    showMessage(
      $('annotationMessage'),
      field.label === 'DOCUMENT_TYPE'
        ? 'Zone mémorisée. Choisissez le type dans la liste corrigée.'
        : 'Zone mémorisée, mais aucun texte lisible n’y a été trouvé.',
      'error',
    );
    renderFields();
    return;
  }
  if (normalizedComparable(value) === normalizedComparable(field.extracted_value)) {
    field.status = 'CONFIRMED';
    field.corrected_value = null;
  } else {
    field.status = 'CORRECTED';
    field.corrected_value = value;
  }
  markDirty();
  renderFields();
  showMessage($('annotationMessage'), `Valeur relue depuis la zone (${source}) et JSON mis à jour.`, 'success');
}

annotationCanvas.addEventListener('pointerdown', event => {
  if (state.selectedField < 0 || !editableAnnotation()) return;
  drawStart = canvasPoint(event);
  annotationCanvas.setPointerCapture(event.pointerId);
});
annotationCanvas.addEventListener('pointermove', event => {
  if (!drawStart) return;
  const { x, y } = canvasPoint(event);
  drawAnnotations({
    x: Math.min(drawStart.x, x), y: Math.min(drawStart.y, y),
    width: Math.abs(x - drawStart.x), height: Math.abs(y - drawStart.y),
  });
});
annotationCanvas.addEventListener('pointerup', async event => {
  if (!drawStart || state.selectedField < 0) return;
  const end = canvasPoint(event);
  const x0 = Math.min(drawStart.x, end.x);
  const y0 = Math.min(drawStart.y, end.y);
  const x1 = Math.max(drawStart.x, end.x);
  const y1 = Math.max(drawStart.y, end.y);
  drawStart = null;
  if (x1 - x0 < 5 || y1 - y0 < 5) return drawAnnotations();
  const fieldIndex = state.selectedField;
  const normalizedBox = [x0, y0, x1, y1].map((value, index) => Math.round(
    value / (index % 2 === 0 ? annotationCanvas.width : annotationCanvas.height) * 1000,
  ));
  state.fields[fieldIndex].evidence = {
    page: state.page,
    bbox: normalizedBox,
  };
  markDirty();
  renderFields();
  await updateFieldFromRegion(fieldIndex, [x0, y0, x1, y1], normalizedBox);
});

function annotationPayload(status) {
  return {
    status,
    note: $('annotationNote').value.trim(),
    field_annotations: state.fields.map(field => ({
      path: field.path,
      label: field.label,
      compartment: fieldCompartment(field),
      status: field.status,
      extracted_value: field.extracted_value,
      corrected_value: field.status === 'CORRECTED' ? field.corrected_value : null,
      evidence: field.evidence || null,
      comment: field.comment || '',
    })),
  };
}

async function revealValidationField(index) {
  const field = state.fields[index];
  if (!field) return;
  state.annotationCompartment = 'ALL';
  state.businessGroup = fieldBusinessGroup(field);
  state.problemsOnly = false;
  $('annotationCompartmentFilter').value = 'ALL';
  $('problemsOnlyToggle').checked = false;
  renderFields();
  await selectField(index);
  fieldList.querySelector(`[data-index="${index}"]`)?.scrollIntoView({
    behavior: 'smooth', block: 'center',
  });
}

function incompleteReviewedFieldIndex() {
  return state.fields.findIndex(field => (
    (field.status === 'CONFIRMED' && !valueText(field.extracted_value).trim())
    || (field.status === 'CORRECTED' && !valueText(field.corrected_value).trim())
  ));
}

function validationTrainingBlocker(issue) {
  const first = state.fields[issue.fieldIndex];
  const second = state.fields[issue.otherFieldIndex];
  if (!second) return {
    fieldIndex: issue.fieldIndex,
    code: issue.code,
    message: `${fieldDisplayName(first)} : ${issue.message}.`,
  };

  const page = Number(first?.evidence?.page);
  const pageText = Number.isInteger(page) && page > 0 ? `Page ${page} — ` : '';
  const names = `« ${fieldDisplayName(first)} » et « ${fieldDisplayName(second)} »`;
  const overlapping = issue.code === 'OVERLAPPING_COMPOSITE_STREET';
  return {
    fieldIndex: issue.fieldIndex,
    otherFieldIndex: issue.otherFieldIndex,
    code: issue.code,
    message: overlapping
      ? `${pageText}Les cadres de ${names} se chevauchent.`
      : `${pageText}${names} utilisent exactement le même cadre sur le PDF.`,
    guidance: overlapping
      ? 'Gardez la voie complète ou ses composants séparés : un même mot ne doit pas être annoté deux fois.'
      : 'Vérifiez les deux champs. Recadrez celui qui pointe au mauvais endroit ; si sa valeur n’est pas imprimée séparément, retirez ce champ ou marquez-le absent.',
  };
}

function validationReport() {
  const counts = {
    CONFIRMED: 0,
    CORRECTED: 0,
    ABSENT: 0,
    AMBIGUOUS: 0,
    UNREVIEWED: 0,
  };
  state.fields.forEach(field => { counts[field.status] = (counts[field.status] || 0) + 1; });
  const blockers = lineItemTools.validate(state.fields).map(message => ({ message, fieldIndex: null }));
  state.fields.forEach((field, fieldIndex) => {
    if (field.status === 'UNREVIEWED') blockers.push({
      fieldIndex,
      message: `${fieldDisplayName(field)} n’a pas été vérifié.`,
    });
    if (field.status === 'CONFIRMED' && !valueText(field.extracted_value).trim()) blockers.push({
      fieldIndex,
      message: `${fieldDisplayName(field)} est confirmé sans valeur extraite.`,
    });
    if (field.status === 'CORRECTED' && !valueText(field.corrected_value).trim()) blockers.push({
      fieldIndex,
      message: `${fieldDisplayName(field)} est corrigé sans valeur corrigée.`,
    });
  });
  annotationTrainingIssues(state.fields).forEach(issue => blockers.push(validationTrainingBlocker(issue)));
  return { counts, blockers };
}

function openValidationReview() {
  const report = validationReport();
  $('validationSummary').textContent = report.blockers.length
    ? `${report.blockers.length} point${report.blockers.length > 1 ? 's' : ''} bloque${report.blockers.length > 1 ? 'nt' : ''} encore la validation.`
    : 'Tous les contrôles sont satisfaits. Cette révision peut entrer dans un dataset.';
  const counts = $('validationCounts');
  counts.replaceChildren();
  [
    ['CONFIRMED', 'Corrects'],
    ['CORRECTED', 'Corrigés'],
    ['ABSENT', 'Absents'],
    ['AMBIGUOUS', 'Ambigus'],
    ['UNREVIEWED', 'Non vérifiés'],
  ].forEach(([status, label]) => {
    const item = document.createElement('div');
    item.className = 'validation-count';
    const value = document.createElement('strong');
    value.textContent = String(report.counts[status] || 0);
    const name = document.createElement('span');
    name.textContent = label;
    item.append(value, name);
    counts.appendChild(item);
  });
  const issues = $('validationIssueList');
  issues.replaceChildren();
  if (!report.blockers.length) {
    const ready = document.createElement('div');
    ready.className = 'validation-ready';
    ready.textContent = '✓ Annotation complète et exploitable pour l’apprentissage.';
    issues.appendChild(ready);
  } else {
    report.blockers.forEach(blocker => {
      if (Number.isInteger(blocker.otherFieldIndex)) {
        const item = document.createElement('div');
        item.className = 'validation-issue validation-issue-pair';
        const message = document.createElement('strong');
        message.textContent = blocker.message;
        const guidance = document.createElement('p');
        guidance.textContent = blocker.guidance;
        const actions = document.createElement('div');
        actions.className = 'validation-issue-actions';
        [blocker.fieldIndex, blocker.otherFieldIndex].forEach((fieldIndex, position) => {
          const button = document.createElement('button');
          button.type = 'button';
          button.textContent = `Ouvrir le champ ${position + 1} : ${fieldDisplayName(state.fields[fieldIndex])}`;
          button.addEventListener('click', async () => {
            $('validationDialog').close();
            await revealValidationField(fieldIndex);
          });
          actions.appendChild(button);
        });
        item.append(message, guidance, actions);
        issues.appendChild(item);
        return;
      }
      const item = document.createElement('button');
      item.type = 'button';
      item.className = `validation-issue ${Number.isInteger(blocker.fieldIndex) ? '' : 'global'}`.trim();
      item.textContent = blocker.message;
      if (Number.isInteger(blocker.fieldIndex)) item.addEventListener('click', async () => {
        $('validationDialog').close();
        await revealValidationField(blocker.fieldIndex);
      });
      else item.disabled = true;
      issues.appendChild(item);
    });
  }
  $('confirmValidationButton').disabled = report.blockers.length > 0;
  $('validationDialog').showModal();
}

async function goToNextProblem() {
  const problemIndexes = new Set(
    annotationTrainingIssues(state.fields)
      .flatMap(issue => [issue.fieldIndex, issue.otherFieldIndex])
      .filter(Number.isInteger),
  );
  const candidates = state.fields
    .map((field, index) => ({ field, index }))
    .filter(item => fieldNeedsAttention(item.field, item.index, problemIndexes));
  if (!candidates.length) {
    showAnnotationFeedback('Aucun problème restant dans cette annotation.', 'success');
    return;
  }
  const next = candidates.find(item => item.index > state.selectedField) || candidates[0];
  await revealValidationField(next.index);
}

async function confirmActiveFieldAndContinue() {
  const field = state.fields[state.selectedField];
  if (!field || !editableAnnotation()) return;
  if (field.status === 'UNREVIEWED') {
    if (!valueText(field.extracted_value).trim() || !field.evidence?.bbox) {
      showAnnotationFeedback('Ce champ doit avoir une valeur et un rectangle source avant confirmation.', 'error');
      return;
    }
    field.status = 'CONFIRMED';
    field.corrected_value = null;
    markDirty();
    renderFields();
  }
  const nextIndex = state.fields.findIndex((candidate, index) => (
    index > state.selectedField && candidate.status === 'UNREVIEWED'
  ));
  if (nextIndex >= 0) await revealValidationField(nextIndex);
  else await goToNextProblem();
}

async function saveAnnotation(status) {
  if (!state.activeDocument) return;
  const lineErrors = lineItemTools.validate(state.fields);
  if (lineErrors.length) {
    showAnnotationFeedback(lineErrors.join(' '), 'error');
    return;
  }
  if (status === 'HUMAN_VALIDATED') {
    const unreviewedCount = state.fields.filter(field => field.status === 'UNREVIEWED').length;
    const unreviewedIndex = state.fields.findIndex(field => field.status === 'UNREVIEWED');
    if (unreviewedIndex >= 0) {
      await revealValidationField(unreviewedIndex);
      showAnnotationFeedback(
        `${unreviewedCount} champ${unreviewedCount > 1 ? 's n’ont' : ' n’a'} pas été vérifié${unreviewedCount > 1 ? 's' : ''}. `
          + `Premier blocage : « ${catalogName(state.fields[unreviewedIndex].label)} ».`,
        'error',
      );
      return;
    }
    const incompleteIndex = incompleteReviewedFieldIndex();
    if (incompleteIndex >= 0) {
      const field = state.fields[incompleteIndex];
      await revealValidationField(incompleteIndex);
      showAnnotationFeedback(
        field.status === 'CORRECTED'
          ? `Le champ « ${catalogName(field.label)} » est marqué Corrigé mais sa valeur corrigée est vide.`
          : `Le champ « ${catalogName(field.label)} » est marqué Confirmé mais sa valeur extraite est vide.`,
        'error',
      );
      return;
    }
    const issue = annotationTrainingIssues(state.fields)[0];
    if (issue) {
      await revealValidationField(issue.fieldIndex);
      showAnnotationFeedback(
        `Le champ « ${catalogName(state.fields[issue.fieldIndex].label)} » n’est pas exploitable : ${issue.message}`,
        'error',
      );
      return;
    }
  }
  const button = status === 'DRAFT' ? $('saveDraftButton') : $('validateButton');
  const previousText = button.textContent;
  button.disabled = true;
  button.textContent = status === 'DRAFT' ? 'Enregistrement…' : 'Validation…';
  showAnnotationFeedback(
    status === 'DRAFT' ? 'Enregistrement du brouillon…' : 'Validation pour l’apprentissage…',
  );
  try {
    await api(`/documents/${encodeURIComponent(state.activeDocument.documentId)}/annotation`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(annotationPayload(status)),
    });
    removeLocalDraft();
    await loadDocuments();
    await openDocument(state.activeDocument.documentId);
    await loadStudioStatus();
    await loadDatasets();
    showAnnotationFeedback(
      status === 'DRAFT'
        ? 'Brouillon enregistré.'
        : 'Annotation validée pour l’apprentissage. Elle est maintenant disponible pour un dataset.',
      'success',
    );
  } catch (error) {
    showAnnotationFeedback(
      `${status === 'DRAFT' ? 'Enregistrement' : 'Validation'} refusé${status === 'DRAFT' ? '' : 'e'} : ${error.message}`,
      'error',
    );
  } finally {
    button.disabled = false;
    button.textContent = previousText;
  }
}

async function loadDatasets() {
  const payload = await api('/datasets');
  state.datasets = payload.items || [];
  renderDatasets();
  renderTraining();
}

async function loadStudioStatus() {
  state.studioStatus = await api('/status');
  renderDatasetReadiness();
}

function renderDatasetReadiness() {
  const target = $('datasetReadiness');
  if (!target) return;
  const validated = state.documents.filter(document => document.status === 'HUMAN_VALIDATED').length;
  const safeValidated = Number(
    state.studioStatus?.trainingSafeValidatedDocuments ?? validated,
  );
  const unsafe = state.studioStatus?.unsafeValidatedDocuments || [];
  const minimum = Number(state.studioStatus?.minimumTrainingDocuments || 20);
  const remaining = Math.max(0, minimum - safeValidated);
  const unsafeText = unsafe.length
    ? ` ${unsafe.length} document(s) déjà validé(s) contiennent d’anciens champs d’adresse à reclasser.`
    : '';
  target.textContent = remaining
    ? `${safeValidated}/${minimum} documents exploitables. Il en manque ${remaining} pour débloquer un premier entraînement technique.${unsafeText}`
    : `${safeValidated} documents exploitables : le seuil technique est atteint. Vérifiez la diversité avant de figer le dataset.${unsafeText}`;
  target.title = unsafe.map(item => (
    `${item.filename} — ${(item.issueCodes || []).join(', ')}`
  )).join('\n');
  target.className = `inline-notice ${remaining ? '' : 'success'}`.trim();
}

function renderDatasets() {
  const container = $('datasetList');
  container.replaceChildren();
  if (!state.datasets.length) {
    const empty = document.createElement('p'); empty.className = 'muted-text'; empty.textContent = 'Aucun dataset créé.'; container.appendChild(empty); return;
  }
  for (const dataset of state.datasets) {
    const card = document.createElement('article'); card.className = 'info-card';
    const title = document.createElement('h3'); title.textContent = `${dataset.name} · v${dataset.version}`;
    const badge = document.createElement('span'); badge.className = `badge ${dataset.status === 'READY' ? '' : 'draft'}`; badge.textContent = dataset.status === 'READY' ? 'Prêt' : 'Brouillon';
    const stats = document.createElement('dl');
    const splits = dataset.splitCounts || {};
    [['Documents', dataset.documentCount], ['Zones revues', dataset.regionCount], ['Labels', (dataset.labels || []).length],
      ['Entraînement', splits.train ?? '—'], ['Validation', splits.validation ?? '—'], ['Test figé', splits.test ?? '—']].forEach(([name, value]) => {
      const dt = document.createElement('dt'); dt.textContent = name; const dd = document.createElement('dd'); dd.textContent = String(value); stats.append(dt, dd);
    });
    card.append(title, badge, stats);
    if (dataset.warnings?.length) {
      const warnings = document.createElement('ul'); warnings.className = 'warning-list';
      dataset.warnings.forEach(text => { const item = document.createElement('li'); item.textContent = text; warnings.appendChild(item); });
      card.appendChild(warnings);
    }
    container.appendChild(card);
  }
}

async function createDataset() {
  const validated = state.documents.filter(document => document.status === 'HUMAN_VALIDATED');
  if (!validated.length) return showMessage($('datasetMessage'), 'Aucun document validé n’est disponible.', 'error');
  const name = window.prompt('Nom du dataset versionné', 'commandes-revues');
  if (!name) return;
  try {
    const dataset = await api('/datasets', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, documentIds: validated.map(document => document.documentId) }),
    });
    showMessage($('datasetMessage'), `Dataset ${dataset.name} v${dataset.version} créé.`, 'success');
    await loadDatasets();
  } catch (error) { showMessage($('datasetMessage'), error.message, 'error'); }
}

async function loadTrainingRuns() {
  const payload = await api('/training-runs');
  state.trainingRuns = payload.items || [];
  renderTraining();
}

function metricPercent(value, signed = false) {
  const number = Number(value);
  if (!Number.isFinite(number)) return '—';
  const prefix = signed && number > 0 ? '+' : '';
  return `${prefix}${(number * 100).toFixed(1)} %`;
}

function benchmarkDecisionLabel(status) {
  return ({
    INSUFFICIENT_HOLDOUT: 'Holdout insuffisant',
    CANDIDATE_BETTER: 'Candidat meilleur',
    REGRESSION: 'Régression détectée',
    REVIEW_REQUIRED: 'Relecture requise',
  })[status] || status || 'Non disponible';
}

function appendBenchmark(card, benchmark) {
  const section = document.createElement('section');
  section.className = 'benchmark-summary';
  const heading = document.createElement('h4');
  heading.textContent = `Benchmark · ${benchmarkDecisionLabel(benchmark.decision?.status)}`;
  const stats = document.createElement('dl');
  [
    ['Documents de test', benchmark.holdout?.documents],
    ['JIN actif · exact', metricPercent(benchmark.activeJin?.regionExactAccuracy)],
    ['Candidat · exact', metricPercent(benchmark.candidate?.regionExactAccuracy)],
    ['Écart', metricPercent(benchmark.delta?.regionExactAccuracy, true)],
    ['F1 tokens métier', metricPercent(benchmark.candidate?.tokenMetrics?.nonOutsideF1)],
    ['Couverture OCR', metricPercent(benchmark.holdout?.wordCoverage)],
  ].forEach(([name, value]) => {
    const dt = document.createElement('dt'); dt.textContent = name;
    const dd = document.createElement('dd'); dd.textContent = String(value ?? '—');
    stats.append(dt, dd);
  });
  section.append(heading, stats);

  const reasons = benchmark.decision?.reasons || [];
  if (reasons.length) {
    const list = document.createElement('ul'); list.className = 'warning-list';
    reasons.forEach(text => { const item = document.createElement('li'); item.textContent = text; list.appendChild(item); });
    section.appendChild(list);
  }

  const labels = Object.entries(benchmark.perLabel || {});
  if (labels.length) {
    const details = document.createElement('details');
    const summary = document.createElement('summary'); summary.textContent = 'Voir les métriques par champ';
    const table = document.createElement('table'); table.className = 'benchmark-table';
    const head = document.createElement('thead');
    const headRow = document.createElement('tr');
    ['Champ', 'Cas', 'JIN actif', 'Candidat', 'Écart'].forEach(text => {
      const cell = document.createElement('th'); cell.textContent = text; headRow.appendChild(cell);
    });
    head.appendChild(headRow); table.appendChild(head);
    const body = document.createElement('tbody');
    labels.forEach(([label, values]) => {
      const row = document.createElement('tr');
      const delta = Number(values.candidateExactAccuracy || 0) - Number(values.baselineExactAccuracy || 0);
      [label, values.support, metricPercent(values.baselineExactAccuracy), metricPercent(values.candidateExactAccuracy), metricPercent(delta, true)].forEach(value => {
        const cell = document.createElement('td'); cell.textContent = String(value); row.appendChild(cell);
      });
      body.appendChild(row);
    });
    table.appendChild(body); details.append(summary, table); section.appendChild(details);
  }
  const safety = document.createElement('p'); safety.className = 'muted-text';
  safety.textContent = 'Aucune promotion automatique : le modèle JIN actif reste inchangé après ce benchmark.';
  section.appendChild(safety);
  card.appendChild(section);
}

function renderTraining() {
  const container = $('trainingList');
  container.replaceChildren();
  for (const dataset of state.datasets.filter(item => item.status === 'READY')) {
    const card = document.createElement('article'); card.className = 'info-card';
    const title = document.createElement('h3'); title.textContent = `Nouveau candidat · ${dataset.name} v${dataset.version}`;
    const splits = dataset.splitCounts || {};
    const text = document.createElement('p'); text.className = 'muted-text'; text.textContent = `${dataset.documentCount} documents, ${dataset.regionCount} zones humaines · ${splits.train || 0}/${splits.validation || 0}/${splits.test || 0} documents entraînement/validation/test.`;
    card.append(title, text);
    if (hasPermission('training.write')) {
      const button = document.createElement('button'); button.className = 'button primary'; button.textContent = 'Lancer l’entraînement';
      button.addEventListener('click', () => prepareTraining(dataset.datasetId));
      card.appendChild(button);
    }
    container.appendChild(card);
  }
  for (const run of state.trainingRuns) {
    const card = document.createElement('article'); card.className = 'info-card';
    const title = document.createElement('h3'); title.textContent = `${run.modelFamily} · ${run.status}`;
    const details = [run.runId, String(run.createdAt).slice(0, 19)];
    if (run.currentStep) details.push(`Étape : ${run.currentStep}`);
    const meta = document.createElement('p'); meta.className = 'muted-text'; meta.textContent = details.join(' · ');
    const command = document.createElement('pre'); command.className = 'command'; command.textContent = run.command;
    card.append(title, meta, command);
    if (run.error) {
      const error = document.createElement('p'); error.className = 'inline-notice error'; error.textContent = run.error;
      card.appendChild(error);
    }
    if (run.benchmark) appendBenchmark(card, run.benchmark);
    container.appendChild(card);
  }
  if (!container.children.length) {
    const empty = document.createElement('p'); empty.className = 'muted-text'; empty.textContent = 'Aucun dataset prêt et aucun entraînement lancé.'; container.appendChild(empty);
  }
}

async function prepareTraining(datasetId) {
  try {
    const run = await api('/training-runs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ datasetId, modelFamily: 'layoutlmv3', baseModel: 'microsoft/layoutlmv3-base' }),
    });
    showMessage($('trainingMessage'), `Entraînement ${run.runId} ajouté à la file.`, 'success');
    await loadTrainingRuns();
  } catch (error) { showMessage($('trainingMessage'), error.message, 'error'); }
}

const roleLabels = {
  VIEWER: 'Lecture',
  ANNOTATOR: 'Annotation',
  VALIDATOR: 'Validation',
  TRAINER: 'Entraînement',
  ADMIN: 'Administration',
};

const serviceTokenPermissions = [
  ['extraction.run', 'Extraction'], ['studio.read', 'Lecture Studio'],
  ['documents.write', 'Import de documents'], ['annotations.draft', 'Brouillons d’annotation'],
  ['annotations.validate', 'Validation d’annotations'], ['datasets.write', 'Création de datasets'],
  ['training.write', 'Entraînements'], ['mcp.full', 'MCP complet'],
];

function selectedServiceTokenPermissions(container) {
  return [...container.querySelectorAll('input[type="checkbox"]:checked')].map(input => input.value);
}

function serviceTokenExpiryFromInput(value) {
  if (!value) return null;
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) throw new Error('Date d’expiration invalide.');
  return date.toISOString();
}

function serviceTokenExpiryToInput(value) {
  if (!value) return '';
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return '';
  const pad = number => String(number).padStart(2, '0');
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`
    + `T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

async function loadNamedServiceTokens() {
  let payload;
  let scopedTokens;
  try {
    const config = await api('/auth/config');
    scopedTokens = Array.isArray(config.serviceTokenPermissions)
      && config.serviceTokenPermissions.includes('extraction.run');
    payload = await api('/admin/service-tokens');
  } catch (error) {
    if (error.status !== 404) throw error;
    $('createServiceTokenButton').disabled = true;
    showMessage($('serviceTokenMessage'), 'La gestion des jetons nommés nécessite la mise à jour de l’API.', 'error');
    return;
  }
  $('createServiceTokenButton').disabled = !scopedTokens;
  if (!scopedTokens) {
    showMessage($('serviceTokenMessage'), 'La limitation des droits nécessite la mise à jour de l’API.', 'error');
  }
  const container = $('namedServiceTokens');
  container.replaceChildren();
  const items = payload.items || [];
  $('namedServiceTokensEmpty').classList.toggle('hidden', items.length > 0);
  for (const token of items) {
    const row = document.createElement('tr');
    for (const value of [token.name, { ACTIVE: 'Actif', EXPIRED: 'Expiré', REVOKED: 'Révoqué' }[token.status] || token.status]) {
      const cell = document.createElement('td');
      cell.textContent = value;
      row.appendChild(cell);
    }
    const permissionCell = document.createElement('td');
    const details = document.createElement('details');
    details.className = 'named-token-permissions-editor';
    const summary = document.createElement('summary');
    const selected = Array.isArray(token.permissions) ? token.permissions : [];
    summary.textContent = `${selected.length} droit(s)`;
    details.appendChild(summary);
    const permissionFields = document.createElement('fieldset');
    permissionFields.className = 'role-picker';
    for (const [value, labelText] of serviceTokenPermissions) {
      const label = document.createElement('label');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.value = value;
      input.checked = selected.includes(value);
      input.disabled = token.status !== 'ACTIVE' || !scopedTokens;
      label.append(input, document.createTextNode(labelText));
      permissionFields.appendChild(label);
    }
    details.appendChild(permissionFields);
    if (token.status === 'ACTIVE' && scopedTokens) {
      const save = document.createElement('button');
      save.type = 'button';
      save.className = 'button secondary compact';
      save.textContent = 'Enregistrer les droits';
      save.addEventListener('click', () => updateNamedServiceTokenPermissions(token.tokenId, permissionFields));
      details.appendChild(save);
    }
    permissionCell.appendChild(details);
    row.appendChild(permissionCell);
    const createdCell = document.createElement('td');
    createdCell.textContent = token.createdAt ? new Date(token.createdAt).toLocaleString('fr-FR') : '—';
    row.appendChild(createdCell);
    const expirationCell = document.createElement('td');
    const expiration = document.createElement('input');
    expiration.type = 'datetime-local';
    expiration.step = '1';
    expiration.value = serviceTokenExpiryToInput(token.expiresAt);
    expiration.setAttribute('aria-label', `Expiration du jeton ${token.name}`);
    expiration.disabled = token.status !== 'ACTIVE';
    expirationCell.appendChild(expiration);
    row.appendChild(expirationCell);
    const actionCell = document.createElement('td');
    const actions = document.createElement('div');
    actions.className = 'named-token-actions';
    if (token.status === 'ACTIVE') {
      const update = document.createElement('button');
      update.type = 'button';
      update.className = 'button secondary compact';
      update.textContent = 'Modifier la date';
      update.addEventListener('click', () => updateNamedServiceToken(token.tokenId, expiration.value));
      actions.appendChild(update);
    }
    if (token.status !== 'REVOKED') {
      const revoke = document.createElement('button');
      revoke.type = 'button';
      revoke.className = 'button danger compact';
      revoke.textContent = 'Révoquer';
      revoke.addEventListener('click', () => revokeNamedServiceToken(token.tokenId, token.name));
      actions.appendChild(revoke);
    }
    actionCell.appendChild(actions);
    row.appendChild(actionCell);
    container.appendChild(row);
  }
}

async function createNamedServiceToken(event) {
  event.preventDefault();
  const button = $('createServiceTokenButton');
  button.disabled = true;
  let created = false;
  try {
    const permissions = selectedServiceTokenPermissions($('newServiceTokenPermissions'));
    if (!permissions.length) throw new Error('Choisissez au moins un droit pour le jeton.');
    const token = await api('/admin/service-tokens', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name: $('newServiceTokenName').value.trim(),
        expiresAt: serviceTokenExpiryFromInput($('newServiceTokenExpiry').value), permissions }),
    });
    $('serviceTokenValue').value = token.token;
    created = true;
    $('serviceTokenValue').type = 'password';
    $('toggleServiceTokenButton').textContent = 'Afficher';
    $('createServiceTokenForm').reset();
    renderConnectionConfigs();
    showMessage($('serviceTokenMessage'), 'Jeton créé. Copiez-le maintenant : il ne sera plus affiché.', 'success');
    await Promise.all([loadNamedServiceTokens(), loadAuditEvents()]);
  } catch (error) {
    showMessage($('serviceTokenMessage'), created
      ? 'Jeton créé, mais la liste n’a pas pu être actualisée. Copiez le secret maintenant.'
      : error.message, 'error');
  } finally {
    button.disabled = false;
  }
}

async function updateNamedServiceToken(tokenId, expiration) {
  try {
    await api(`/admin/service-tokens/${encodeURIComponent(tokenId)}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ expiresAt: serviceTokenExpiryFromInput(expiration) }),
    });
    showMessage($('serviceTokenMessage'), 'Expiration mise à jour.', 'success');
    await Promise.all([loadNamedServiceTokens(), loadAuditEvents()]);
  } catch (error) { showMessage($('serviceTokenMessage'), error.message, 'error'); }
}

async function updateNamedServiceTokenPermissions(tokenId, container) {
  try {
    const permissions = selectedServiceTokenPermissions(container);
    if (!permissions.length) throw new Error('Choisissez au moins un droit pour le jeton.');
    await api(`/admin/service-tokens/${encodeURIComponent(tokenId)}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ permissions }),
    });
    showMessage($('serviceTokenMessage'), 'Droits mis à jour.', 'success');
    await Promise.all([loadNamedServiceTokens(), loadAuditEvents()]);
  } catch (error) { showMessage($('serviceTokenMessage'), error.message, 'error'); }
}

async function revokeNamedServiceToken(tokenId, name) {
  if (!window.confirm(`Révoquer le jeton « ${name} » ? Cette action est définitive.`)) return;
  try {
    await api(`/admin/service-tokens/${encodeURIComponent(tokenId)}/revoke`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true }),
    });
    showMessage($('serviceTokenMessage'), 'Jeton révoqué.', 'success');
    await Promise.all([loadNamedServiceTokens(), loadAuditEvents()]);
  } catch (error) { showMessage($('serviceTokenMessage'), error.message, 'error'); }
}

async function loadServiceTokenStatus() {
  const status = await api('/admin/service-token');
  const label = $('serviceTokenStatus');
  const button = $('rotateServiceTokenButton');
  if (status.source === 'environment') {
    label.textContent = status.rotatable
      ? 'Un jeton historique issu de la configuration est actif. Vous pouvez le remplacer ici.'
      : 'Un jeton historique issu de la configuration est actif, mais son stockage partagé n’est pas configuré.';
  } else if (status.configured) {
    label.textContent = 'Jeton historique partagé actif, stocké dans le volume sécurisé de JIN Studio.';
  } else {
    label.textContent = 'Aucun jeton historique configuré.';
  }
  if (!status.mcpShared) {
    label.textContent += ' MCP utilise un jeton distinct géré par la configuration de la VM.';
  }
  button.disabled = !status.rotatable;
  button.title = status.rotatable ? '' : 'Le stockage partagé des jetons JIN Studio n’est pas configuré';
}

async function rotateServiceTokenFromUi() {
  const accepted = window.confirm(
    'Remplacer le jeton historique révoquera immédiatement le précédent. Les jetons nommés ne seront pas affectés. Continuer ?',
  );
  if (!accepted) return;
  try {
    const payload = await api('/admin/service-token/rotate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ confirm: true }),
    });
    $('serviceTokenValue').value = payload.token;
    $('serviceTokenValue').type = 'password';
    $('toggleServiceTokenButton').textContent = 'Afficher';
    renderConnectionConfigs();
    showMessage(
      $('serviceTokenMessage'),
      'Jeton créé. Copiez-le maintenant : il ne sera plus affiché après effacement ou rechargement.',
      'success',
    );
    await Promise.all([loadServiceTokenStatus(), loadAuditEvents()]);
  } catch (error) {
    showMessage($('serviceTokenMessage'), error.message, 'error');
  }
}

async function copyServiceToken() {
  const value = $('serviceTokenValue').value;
  if (!value) return;
  try {
    await navigator.clipboard.writeText(value);
    showMessage($('serviceTokenMessage'), 'Jeton copié dans le presse-papiers.', 'success');
  } catch (_) {
    $('serviceTokenValue').select();
    showMessage($('serviceTokenMessage'), 'Copie automatique indisponible : utilisez Ctrl+C.', 'error');
  }
}

function clearServiceTokenView() {
  $('serviceTokenValue').value = '';
  $('serviceTokenValue').type = 'password';
  $('toggleServiceTokenButton').textContent = 'Afficher';
  renderConnectionConfigs();
}

function hideServiceToken() {
  clearServiceTokenView();
  showMessage($('serviceTokenMessage'), 'Jeton effacé de cette page. Le jeton actif côté serveur n’a pas été révoqué.', 'success');
}

function toggleServiceTokenVisibility() {
  const input = $('serviceTokenValue');
  const reveal = input.type === 'password';
  input.type = reveal ? 'text' : 'password';
  $('toggleServiceTokenButton').textContent = reveal ? 'Masquer' : 'Afficher';
}

function normalizedConnectionBaseUrl() {
  let value = $('connectionBaseUrl').value.trim() || window.location.origin;
  if (!/^https?:\/\//i.test(value)) value = `https://${value}`;
  return value.replace(/\/+$/, '');
}

function connectionTokenOrPlaceholder() {
  return $('serviceTokenValue').value.trim() || '<JETON_JIN_STUDIO>';
}

function renderConnectionConfigs() {
  const baseUrl = normalizedConnectionBaseUrl();
  const token = connectionTokenOrPlaceholder();
  const authorization = `Bearer ${token}`;
  const mcpUrl = `${baseUrl}/mcp`;
  const usesGenericJson = $('mcpConfigFormat').value === 'json';

  if (usesGenericJson) {
    $('mcpConnectionConfig').value = JSON.stringify({
      mcpServers: {
        'jin-studio': {
          type: 'streamable-http',
          url: mcpUrl,
          headers: { Authorization: authorization },
        },
      },
    }, null, 2);
  } else {
    $('mcpConnectionConfig').value = [
      '[mcp_servers.jin_studio]',
      `url = ${JSON.stringify(mcpUrl)}`,
      `http_headers = { Authorization = ${JSON.stringify(authorization)} }`,
      'required = true',
    ].join('\n');
  }
  $('mcpConfigLocation').textContent = usesGenericJson
    ? 'À coller dans la section MCP du client compatible Streamable HTTP.'
    : 'Pour Codex : à coller dans ~/.codex/config.toml.';

  $('apiConnectionConfig').value = JSON.stringify({
    baseUrl: `${baseUrl}/api/studio`,
    headers: { Authorization: authorization },
  }, null, 2);
}

async function copyGeneratedConfig(elementId, description) {
  const element = $(elementId);
  try {
    await navigator.clipboard.writeText(element.value);
    showMessage($('serviceTokenMessage'), `${description} copiée dans le presse-papiers.`, 'success');
  } catch (_) {
    element.focus();
    element.select();
    showMessage($('serviceTokenMessage'), 'Copie automatique indisponible : utilisez Ctrl+C.', 'error');
  }
}

async function loadUsers() {
  const payload = await api('/users');
  state.users = payload.items || [];
  renderUsers();
}

function renderUsers() {
  const container = $('userList');
  container.replaceChildren();
  for (const user of state.users) {
    const card = document.createElement('article');
    card.className = `user-card ${user.active ? '' : 'inactive'}`;
    const identity = document.createElement('div');
    identity.className = 'user-identity';
    const name = document.createElement('input');
    name.value = user.displayName;
    name.maxLength = 120;
    name.setAttribute('aria-label', `Nom affiché de ${user.username}`);
    const username = document.createElement('strong');
    username.textContent = user.username;
    const lastLogin = document.createElement('span');
    lastLogin.className = 'muted-text';
    lastLogin.textContent = user.lastLoginAt ? `Dernière connexion : ${String(user.lastLoginAt).slice(0, 16).replace('T', ' ')}` : 'Jamais connecté';
    identity.append(name, username, lastLogin);

    const roles = document.createElement('div');
    roles.className = 'role-picker compact-roles';
    for (const [code, labelText] of Object.entries(roleLabels)) {
      const label = document.createElement('label');
      const checkbox = document.createElement('input');
      checkbox.type = 'checkbox';
      checkbox.value = code;
      checkbox.checked = user.roles.includes(code);
      checkbox.dataset.role = code;
      label.append(checkbox, document.createTextNode(labelText));
      roles.appendChild(label);
    }

    const actions = document.createElement('div');
    actions.className = 'user-actions';
    const activeLabel = document.createElement('label');
    const active = document.createElement('input');
    active.type = 'checkbox';
    active.checked = user.active;
    activeLabel.append(active, document.createTextNode('Compte actif'));
    const save = document.createElement('button');
    save.type = 'button';
    save.className = 'button primary compact';
    save.textContent = 'Enregistrer';
    save.addEventListener('click', async () => {
      const selectedRoles = [...roles.querySelectorAll('input:checked')].map(input => input.value);
      try {
        await api(`/users/${encodeURIComponent(user.userId)}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ displayName: name.value.trim(), roles: selectedRoles, active: active.checked }),
        });
        showMessage($('userMessage'), `Compte ${user.username} mis à jour.`, 'success');
        await loadUsers();
        await loadAuditEvents();
      } catch (error) { showMessage($('userMessage'), error.message, 'error'); }
    });
    const reset = document.createElement('button');
    reset.type = 'button';
    reset.className = 'button secondary compact';
    reset.textContent = 'Changer le mot de passe';
    reset.addEventListener('click', () => resetPassword(user));
    actions.append(activeLabel, save, reset);
    card.append(identity, roles, actions);
    container.appendChild(card);
  }
}

async function createUser(event) {
  event.preventDefault();
  const roles = [...document.querySelectorAll('input[name="newUserRole"]:checked')].map(input => input.value);
  try {
    const user = await api('/users', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        username: $('newUsername').value.trim(),
        displayName: $('newDisplayName').value.trim(),
        password: $('newPassword').value,
        roles,
      }),
    });
    $('createUserForm').reset();
    document.querySelector('input[name="newUserRole"][value="ANNOTATOR"]').checked = true;
    showMessage($('userMessage'), `Compte ${user.username} créé.`, 'success');
    await loadUsers();
    await loadAuditEvents();
  } catch (error) { showMessage($('userMessage'), error.message, 'error'); }
}

async function resetPassword(user) {
  const password = window.prompt(`Nouveau mot de passe pour ${user.username}`);
  if (password == null) return;
  const confirmation = window.prompt('Confirmez le nouveau mot de passe');
  if (confirmation !== password) {
    return showMessage($('userMessage'), 'Les mots de passe ne correspondent pas.', 'error');
  }
  if (password.length < state.passwordMinLength) {
    return showMessage($('userMessage'), `Le mot de passe doit contenir au moins ${state.passwordMinLength} caractères.`, 'error');
  }
  try {
    await api(`/users/${encodeURIComponent(user.userId)}/password`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password }),
    });
    if (user.userId === state.user.userId) {
      await logout();
      loginError.textContent = 'Mot de passe modifié. Reconnectez-vous.';
      loginError.classList.remove('hidden');
      return;
    }
    showMessage($('userMessage'), `Mot de passe de ${user.username} modifié.`, 'success');
    await loadAuditEvents();
  } catch (error) { showMessage($('userMessage'), error.message, 'error'); }
}

async function loadAuditEvents() {
  const payload = await api('/audit-events?limit=200');
  state.auditEvents = payload.items || [];
  const container = $('auditList');
  container.replaceChildren();
  for (const event of state.auditEvents) {
    const row = document.createElement('div');
    row.className = 'audit-row';
    const when = document.createElement('time');
    when.textContent = String(event.createdAt || '').slice(0, 19).replace('T', ' ');
    const actor = document.createElement('strong');
    actor.textContent = event.actorUsername;
    const action = document.createElement('span');
    action.textContent = event.action;
    const target = document.createElement('span');
    target.className = 'muted-text';
    target.textContent = [event.targetType, event.targetId].filter(Boolean).join(' · ');
    row.append(when, actor, action, target);
    container.appendChild(row);
  }
  if (!container.children.length) {
    const empty = document.createElement('p');
    empty.className = 'muted-text';
    empty.textContent = 'Aucune activité enregistrée.';
    container.appendChild(empty);
  }
}

$('connectButton').addEventListener('click', connect);
passwordInput.addEventListener('keydown', event => { if (event.key === 'Enter') connect(); });
$('logoutButton').addEventListener('click', logout);
$('changePasswordButton').addEventListener('click', changeOwnPassword);
$('createUserForm').addEventListener('submit', createUser);
$('refreshAuditButton').addEventListener('click', () => loadAuditEvents().catch(error => showMessage($('userMessage'), error.message, 'error')));
$('createServiceTokenForm').addEventListener('submit', createNamedServiceToken);
$('rotateServiceTokenButton').addEventListener('click', rotateServiceTokenFromUi);
$('copyServiceTokenButton').addEventListener('click', copyServiceToken);
$('toggleServiceTokenButton').addEventListener('click', toggleServiceTokenVisibility);
$('hideServiceTokenButton').addEventListener('click', hideServiceToken);
$('connectionBaseUrl').addEventListener('input', renderConnectionConfigs);
$('serviceTokenValue').addEventListener('input', renderConnectionConfigs);
$('mcpConfigFormat').addEventListener('change', renderConnectionConfigs);
$('copyMcpConfigButton').addEventListener('click', () => copyGeneratedConfig('mcpConnectionConfig', 'Configuration MCP'));
$('copyApiConfigButton').addEventListener('click', () => copyGeneratedConfig('apiConnectionConfig', 'Configuration API'));
$('documentInput').addEventListener('change', event => uploadDocument(event.target.files?.[0]));
$('documentSearch').addEventListener('input', renderDocumentList);
$('documentStatusFilter').addEventListener('change', renderDocumentList);
$('annotationMaskSelect').addEventListener('change', event => {
  const mask = state.annotationMasks.find(item => item.maskId === event.target.value);
  $('applyAnnotationMaskButton').disabled = !mask || !hasPermission('annotations.draft');
  if (!mask) return showMessage($('annotationMaskMessage'), '');
  const reasons = maskCompatibility(mask);
  showMessage(
    $('annotationMaskMessage'),
    reasons.length
      ? `Compatibilité à contrôler : ${reasons.join(', ')}.`
      : `Masque compatible : ${mask.fieldCount} champ(s), ${mask.pageCount} page(s).`,
    reasons.length ? 'error' : 'success',
  );
});
$('saveAnnotationMaskButton').addEventListener('click', saveCurrentAsAnnotationMask);
$('applyAnnotationMaskButton').addEventListener('click', applySelectedAnnotationMask);
$('rereadWithModelButton').addEventListener('click', rereadWithJinModel);
$('workspaceModeSelect').addEventListener('change', event => {
  state.workspaceMode = event.target.value === 'REVIEW' ? 'REVIEW' : 'ANNOTATE';
  state.problemsOnly = false;
  $('problemsOnlyToggle').checked = false;
  renderFields();
});
$('problemsOnlyToggle').addEventListener('change', event => {
  state.problemsOnly = event.target.checked;
  renderFields();
});
$('nextProblemButton').addEventListener('click', goToNextProblem);
$('undoAnnotationButton').addEventListener('click', undoAnnotation);
$('redoAnnotationButton').addEventListener('click', redoAnnotation);
$('restoreLocalDraftButton').addEventListener('click', () => {
  if (!state.localRecovery?.snapshot) return;
  try {
    state.undoStack.push(state.historySnapshot);
    state.redoStack = [];
    restoreHistorySnapshot(state.localRecovery.snapshot);
    state.localRecovery = null;
    $('localRecoveryNotice').classList.add('hidden');
    showAnnotationFeedback('Brouillon local restauré. Relisez-le puis enregistrez-le sur le serveur.', 'success');
  } catch (_) {
    removeLocalDraft();
    $('localRecoveryNotice').classList.add('hidden');
    showAnnotationFeedback('Le brouillon local était illisible et a été supprimé.', 'error');
  }
});
$('discardLocalDraftButton').addEventListener('click', () => {
  removeLocalDraft();
  state.localRecovery = null;
  $('localRecoveryNotice').classList.add('hidden');
  showAnnotationFeedback('Le brouillon local a été ignoré. La version du serveur reste active.');
});
$('moveFieldSelectionUpButton').addEventListener('click', () => moveSelectedFields(-1));
$('moveFieldSelectionDownButton').addEventListener('click', () => moveSelectedFields(1));
$('clearFieldSelectionButton').addEventListener('click', () => {
  clearMultiFieldSelection();
  renderFields();
});
$('annotationCompartmentFilter').addEventListener('change', event => {
  state.annotationCompartment = event.target.value;
  const firstVisible = state.fields.findIndex(field => (
    state.annotationCompartment === 'ALL'
    || fieldCompartment(field) === state.annotationCompartment
  ));
  if (firstVisible >= 0) state.selectedField = firstVisible;
  renderFields();
  if (firstVisible >= 0) selectField(firstVisible);
});
$('confirmAllButton').addEventListener('click', () => {
  let confirmed = 0;
  let missingRegion = 0;
  state.fields.forEach(field => {
    if (field.status !== 'UNREVIEWED') return;
    const value = effectiveValue(field);
    if (!field.evidence?.bbox || value == null || value === '') {
      missingRegion += 1;
      return;
    }
    field.status = 'CONFIRMED';
    confirmed += 1;
  });
  markDirty();
  renderFields();
  const suffix = missingRegion
    ? ` ${missingRegion} champ(s) restent à vérifier faute de rectangle source ou de valeur.`
    : '';
  showMessage(
    $('annotationMessage'),
    `${confirmed} champ(s) confirmé(s).${suffix}`,
    missingRegion ? 'error' : 'success',
  );
});
function preferredNewFieldCompartment() {
  const selectedCompartment = fieldCompartment(state.fields[state.selectedField]);
  return state.annotationCompartment === 'FOOTER'
    || (state.annotationCompartment === 'ALL' && selectedCompartment === 'FOOTER')
    ? 'FOOTER'
    : 'HEADER';
}

function renderNewFieldHelp() {
  const label = $('newFieldLabel').value;
  $('newFieldHelp').replaceChildren();
  const title = document.createElement('strong');
  title.textContent = catalogName(label);
  const help = document.createElement('p');
  help.textContent = catalogHelp(label);
  const example = document.createElement('p');
  example.innerHTML = '<strong>Exemple :</strong> ';
  example.append(document.createTextNode(catalogExample(label)));
  $('newFieldHelp').append(title, help, example);
}

function openAddRegularFieldDialog() {
  if (state.annotationCompartment === 'LINE_ITEMS') {
    const selectedLineIndex = fieldLineIndex(state.fields[state.selectedField]);
    if (selectedLineIndex >= 0) return addLineItemField(selectedLineIndex);
    return addLineItem();
  }
  const available = state.catalog.filter(item => (
    item.selectable !== false
    &&
    !lineItemTools.isLineItemLabel(item.label)
    && !duplicateLabelExists(item.label)
  ));
  if (!available.length) {
    return showMessage(
      $('annotationMessage'),
      'Tous les champs disponibles sont déjà présents dans l’annotation.',
      'error',
    );
  }
  const select = $('newFieldLabel');
  select.replaceChildren();
  available
    .sort((left, right) => String(left.name).localeCompare(String(right.name), 'fr'))
    .forEach(item => {
      const option = document.createElement('option');
      option.value = item.label;
      option.textContent = item.name;
      select.appendChild(option);
    });
  const preferredCompartment = preferredNewFieldCompartment();
  $('newFieldCompartment').value = preferredCompartment;
  const preferred = available.find(item => (
    fieldCompartment({ label: item.label, path: item.defaultPath }) === preferredCompartment
  ));
  if (preferred) select.value = preferred.label;
  renderNewFieldHelp();
  $('addFieldDialog').showModal();
}

function confirmAddRegularField() {
  const label = $('newFieldLabel').value;
  const preferredCompartment = $('newFieldCompartment').value === 'FOOTER' ? 'FOOTER' : 'HEADER';
  if (!label || duplicateLabelExists(label)) {
    $('addFieldDialog').close();
    return showMessage($('annotationMessage'), 'Ce champ existe déjà dans l’annotation.', 'error');
  }
  const field = {
    path: availableCanonicalPath(label),
    label,
    compartment: preferredCompartment,
    status: 'UNREVIEWED',
    extracted_value: '',
    corrected_value: null,
    evidence: null,
    comment: '',
  };
  state.fields.push(field);
  compactLineItemIndexes();
  const index = state.fields.indexOf(field);
  state.selectedField = index;
  state.businessGroup = fieldBusinessGroup(field);
  if (state.annotationCompartment !== 'ALL') {
    state.annotationCompartment = fieldCompartment(field);
    $('annotationCompartmentFilter').value = state.annotationCompartment;
  }
  $('addFieldDialog').close();
  markDirty();
  renderFields();
  fieldList.querySelector(`[data-index="${index}"]`)?.scrollIntoView({
    behavior: 'smooth', block: 'center',
  });
}
$('newFieldLabel').addEventListener('change', renderNewFieldHelp);
$('confirmAddFieldButton').addEventListener('click', confirmAddRegularField);
$('addFieldButton').addEventListener('click', openAddRegularFieldDialog);
$('addFieldTopButton').addEventListener('click', openAddRegularFieldDialog);
$('addLineItemButton').addEventListener('click', addLineItem);
$('saveDraftButton').addEventListener('click', () => saveAnnotation('DRAFT'));
$('validateButton').addEventListener('click', openValidationReview);
$('confirmValidationButton').addEventListener('click', async () => {
  $('validationDialog').close();
  await saveAnnotation('HUMAN_VALIDATED');
});
$('createDatasetButton').addEventListener('click', createDataset);
$('previousPageButton').addEventListener('click', async () => { if (state.page > 1) { state.page -= 1; await renderPdfPage(); } });
$('nextPageButton').addEventListener('click', async () => { if (state.pdf && state.page < state.pdf.numPages) { state.page += 1; await renderPdfPage(); } });
$('zoomOutButton').addEventListener('click', () => setZoom(state.zoom - ZOOM_STEP));
$('zoomInButton').addEventListener('click', () => setZoom(state.zoom + ZOOM_STEP));
$('fitWidthButton').addEventListener('click', () => setZoom(1));
$('focusFieldButton').addEventListener('click', focusSelectedField);
showOtherAnnotationsToggle.addEventListener('change', event => {
  state.showOtherAnnotations = event.target.checked;
  try {
    window.localStorage.setItem(
      OTHER_ANNOTATIONS_VISIBILITY_KEY,
      String(state.showOtherAnnotations),
    );
  } catch (_) { /* The visual preference remains active for this page. */ }
  drawAnnotations();
});
$('annotationNote').addEventListener('input', markDirty);

document.addEventListener('keydown', event => {
  const key = event.key.toLowerCase();
  const command = event.ctrlKey || event.metaKey;
  if (command && key === 's' && state.activeDocument) {
    event.preventDefault();
    saveAnnotation('DRAFT');
    return;
  }
  const editing = event.target instanceof HTMLElement && (
    ['INPUT', 'TEXTAREA', 'SELECT'].includes(event.target.tagName)
    || event.target.isContentEditable
  );
  if (command && !editing && key === 'z') {
    event.preventDefault();
    if (event.shiftKey) redoAnnotation();
    else undoAnnotation();
    return;
  }
  if (command && !editing && key === 'y') {
    event.preventDefault();
    redoAnnotation();
    return;
  }
  if (!state.activeDocument || editing) return;
  if (event.altKey && ['arrowup', 'arrowdown'].includes(key)) {
    event.preventDefault();
    const direction = key === 'arrowup' ? -1 : 1;
    if (selectedFieldObjects().length) moveSelectedFields(direction);
    else moveField(state.selectedField, direction);
    return;
  }
  if (event.key === 'Enter') {
    event.preventDefault();
    confirmActiveFieldAndContinue();
    return;
  }
  if (['a', 'm'].includes(key) && editableAnnotation()) {
    event.preventDefault();
    const field = state.fields[state.selectedField];
    if (!field) return;
    field.status = key === 'a' ? 'ABSENT' : 'AMBIGUOUS';
    field.corrected_value = null;
    markDirty();
    renderFields();
  }
});

window.addEventListener('beforeunload', event => {
  if (!state.dirty) return;
  event.preventDefault();
  event.returnValue = '';
});

document.querySelectorAll('.section-tab').forEach(button => {
  button.addEventListener('click', () => activateSection(button.dataset.section));
});
$('returnToAnnotationButton').addEventListener('click', () => activateSection('annotations'));

api('/auth/config').then(config => {
  state.passwordMinLength = Number(config.passwordMinLength || 8);
  $('newPassword').minLength = state.passwordMinLength;
  if (!config.hasUsers) {
    $('setupHint').textContent = 'Aucun compte n’existe encore. Un administrateur doit créer le premier compte avec la commande indiquée dans la documentation.';
    $('setupHint').classList.remove('hidden');
  }
}).catch(() => {});
$('connectionBaseUrl').value = window.location.origin;
renderConnectionConfigs();
restoreSession();
