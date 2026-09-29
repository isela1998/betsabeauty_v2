var tbProduct;

// Escapa texto antes de insertarlo como HTML en la tabla o en alertas. Sin
// esto, un nombre de producto como <img src=x onerror=...> se ejecutaba en
// el navegador de cualquiera que abriera el listado (XSS almacenado).
function escapeHtml(value) {
  return $('<div>').text(value == null ? '' : value).html();
}

function productConfig() {
  return window.PRODUCT_CONFIG || { isSuperuser: false, activeSedeId: null };
}

// Texto plano seguro en pantalla; para ordenar/filtrar se usa el dato crudo.
function textRender(data, type) {
  return type === 'display' ? escapeHtml(data) : data;
}

function getData() {
  var cfg = productConfig();
  $('#i_card_title').removeClass().addClass('text-dark fas fa-boxes');
  $('#i_card_title2').removeClass().addClass('text-dark fas fa-th-list');

  // Las columnas se configuran una por una (en vez de con columnDefs y
  // índices negativos): agregar o quitar una columna ya no rompe las demás.
  tbProduct = $('#data').DataTable({
    ordering: true,
    searching: true,
    pageLength: 10,
    paging: true,
    info: false,
    pagingType: 'simple_numbers',
    responsive: false,
    autoWidth: false,
    destroy: true,
    deferRender: true,
    ajax: {
      url: window.location.pathname,
      type: 'POST',
      // La sede NO se envía desde el navegador: el servidor usa la sede
      // activa de la sesión (validada contra lo que el usuario puede ver).
      data: { action: 'searchdata' },
      dataSrc: function (json) {
        if (json && json.error) {
          message_error(json.error);
          return [];
        }
        return json;
      },
    },
    columns: [
      { data: 'code', render: textRender },
      { data: 'category.name', render: textRender },
      { data: 'type_product.name', render: textRender },
      {
        data: 'product',
        render: function (data, type, row) {
          if (type === 'display') {
            return '<span>' + escapeHtml(row.brand) + ' ' + escapeHtml(data) + '</span>';
          }
          return row.brand + ' ' + data;
        },
      },
      { data: 'description', render: textRender },
      {
        // Solo visible cuando se están viendo TODAS las sedes a la vez
        data: 'sede.name',
        className: 'text-center',
        visible: !cfg.activeSedeId,
        render: textRender,
      },
      {
        data: 'quantity',
        className: 'text-center',
        render: function (data, type, row) {
          if (type !== 'display') return data;
          return '<span class="' + escapeHtml(row.css) + '" style="width: 30px;">' + escapeHtml(data) + '</span>';
        },
      },
      {
        // El costo solo lo recibe (y ve) un superusuario; el servidor no lo envía a los demás
        data: 'cost',
        className: 'text-center',
        defaultContent: '',
        visible: cfg.isSuperuser,
        render: $.fn.dataTable.render.number('.', ',', 2),
      },
      { data: 'price_dl', className: 'text-center', render: $.fn.dataTable.render.number('.', ',', 2) },
      { data: 'price_bs', className: 'text-center', render: $.fn.dataTable.render.number('.', ',', 2) },
      {
        data: 'id',
        className: 'text-center',
        orderable: false,
        visible: cfg.isSuperuser,
        render: function () {
          return (
            '<a href="#" rel="edit" data-title="Editar datos" type="button" class="btn btn-warning btn-smp btn-flat"><i class="fas text-dark fa-edit"></i></a> ' +
            '<a href="#" rel="increase" data-title="Incrementar" type="button" class="btn btn-info btn-smp btn-flat"><i class="fas text-dark fa-plus"></i></a> ' +
            '<a href="#" rel="delete" data-title="Quitar de esta sede" type="button" class="btn btn-danger btn-smp btn-flat"><i class="fas text-dark fa-trash-alt"></i></a> '
          );
        },
      },
    ],
    dom: '<"myCustomClass"f>rt<"bottom"lp><"clear">',
    fnDrawCallback: function () {
      $("input[type='search']").attr('id', 'searchBox');
      $("input[type='search']").attr('autocomplete', 'off');
      $("select[name='data_length'], #searchBox").removeClass('input-sm');
      $('#searchBox').css('width', '350px').focus();
      $('#data').removeClass('dataTables_filter');
    },
  });
}

function reloadTable() {
  // null, false: conserva la página actual en vez de saltar a la primera
  tbProduct.ajax.reload(null, false);
}

// Recarga la página (para refrescar los <select> de categoría/tipo) después de
// dejar ver el mensaje de éxito. Antes se hacía setTimeout(window.location.reload(), 5000),
// que ejecuta el reload de inmediato y el mensaje nunca llegaba a verse.
function reloadPageSoon() {
  setTimeout(function () {
    window.location.reload();
  }, 1500);
}

function rowData(element) {
  return tbProduct.row($(element).closest('tr')).data();
}

// Envía un formulario por AJAX. Deshabilita el botón mientras se procesa:
// un doble clic ya no crea el producto dos veces ni incrementa el stock dos veces.
function postForm($form, onSuccess, onError) {
  var $btn = $form.find('button[type="submit"]');
  $btn.prop('disabled', true);
  $.ajax({
    url: window.location.pathname,
    type: 'POST',
    data: new FormData($form[0]),
    dataType: 'json',
    processData: false,
    contentType: false,
  })
    .done(function (data) {
      if (data.hasOwnProperty('error')) {
        message_error(data.error);
        if (onError) onError(data);
        return;
      }
      onSuccess(data);
    })
    .fail(function (jqXHR, textStatus, errorThrown) {
      message_error(textStatus + ': ' + errorThrown);
    })
    .always(function () {
      $btn.prop('disabled', false);
    });
}

function openProductModal(mode, row) {
  var $form = $('.formProduct');
  var $title = $('#modalProduct .modal-title');
  var isAdd = mode === 'add';

  $form[0].reset();
  $form.find('input[name="action"]').val(mode);
  $form.find('input[name="id"]').val(isAdd ? 0 : row.id);
  $form.find('input[name="version"]').val(isAdd ? '' : row.version);
  $form.find('input[name="product_version"]').val(isAdd ? '' : row.product_version);
  $form.find('input[name="quantity_seen"]').val(isAdd ? '0' : row.quantity);

  // La sede solo se elige al agregar; al editar se deshabilita para que no se envíe
  $('#group-sede').toggle(isAdd).find('select, input').prop('disabled', !isAdd);

  $title.find('#i_modal_title').removeClass().addClass(isAdd ? 'fas text-primary fa-plus' : 'fas text-primary fa-edit');
  $title.find('#span_modal_title').text(isAdd ? 'Agregar Producto' : 'Editar Producto (' + row.sede.name + ')');
  document.getElementById('btn_submit').innerHTML = isAdd
    ? '<i class="fas fa-save"></i> Guardar'
    : '<i class="fas fa-sync"></i> Actualizar';

  if (!isAdd) {
    $form.find('input[name="code"]').val(row.code);
    $form.find('select[name="category"]').val(row.category.id);
    $form.find('select[name="type_product"]').val(row.type_product.id);
    $form.find('input[name="product"]').val(row.product);
    $form.find('input[name="brand"]').val(row.brand);
    $form.find('textarea[name="description"]').val(row.description);
    $form.find('input[name="quantity"]').val(row.quantity);
    $form.find('input[name="cost"]').val(row.cost);
    $form.find('input[name="price_dl"]').val(row.price_dl);
  }
  $('#modalProduct').modal('show');
}

$(function () {
  document.getElementById('btn-report').innerHTML =
    '<a href="/panel/productos/inventario/pdf/" target="_blank" class="btn btn-outline-info"><i class="fas fa-arrow-circle-down"></i> <i class="fas fa-file-pdf"></i> Descargar Reporte</a>';

  getData();

  $('.btnAdd').on('click', function () {
    openProductModal('add');
  });

  $('.btnAddCategory').on('click', function () {
    $('.formCategory')[0].reset();
    $('#modalCategory').modal('show');
  });

  $('.btnAddType').on('click', function () {
    $('.formType')[0].reset();
    $('#modalType').modal('show');
  });

  $('#data tbody')
    .on('click', 'a[rel="edit"]', function (e) {
      e.preventDefault();
      openProductModal('edit', rowData(this));
    })
    .on('click', 'a[rel="increase"]', function (e) {
      e.preventDefault();
      var row = rowData(this);
      var $form = $('.formIncreaseProduct');
      $form[0].reset();
      $form.find('input[name="id"]').val(row.id);
      $form
        .find('input[name="name_product"]')
        .val(row.brand + ' ' + row.product + ' (' + row.type_product.name + ') - ' + row.sede.name);
      $form.find('input[name="dsp-inventary"]').val(row.quantity);
      $('#modalIncreaseProduct').modal('show');
    })
    .on('click', 'a[rel="delete"]', function (e) {
      e.preventDefault();
      var row = rowData(this);
      var parameters = new FormData();
      parameters.append('action', 'delete');
      parameters.append('id', row.id);
      submit_with_ajax_msj(
        window.location.pathname,
        'Notificación',
        '¿Está seguro de quitar <b>' + escapeHtml(row.brand + ' ' + row.product) +
          '</b> del inventario de la sede <b>' + escapeHtml(row.sede.name) + '</b>?',
        parameters,
        function () {
          alertSweetSuccess('Listado de Productos actualizado');
          reloadTable();
        }
      );
    });

  $('.formProduct').on('submit', function (e) {
    e.preventDefault();
    convertToUpperCase();
    postForm(
      $(this),
      function (data) {
        $('#modalProduct').modal('hide');
        alertSweetSuccess(data.message || 'Producto guardado con éxito');
        reloadTable();
      },
      function (data) {
        // Otro usuario modificó el producto: los datos del modal ya no son
        // válidos. Se cierra y se recarga la lista para que reabra el producto.
        if (data.conflict) {
          $('#modalProduct').modal('hide');
          reloadTable();
        }
      }
    );
  });

  $('.formCategory').on('submit', function (e) {
    e.preventDefault();
    convertToUpperCase();
    postForm($(this), function () {
      $('#modalCategory').modal('hide');
      alertSweetSuccess('Nueva categoría registrada');
      reloadPageSoon();
    });
  });

  $('.formType').on('submit', function (e) {
    e.preventDefault();
    convertToUpperCase();
    postForm($(this), function () {
      $('#modalType').modal('hide');
      alertSweetSuccess('Nuevo tipo de producto registrado');
      reloadPageSoon();
    });
  });

  $('.formIncreaseProduct').on('submit', function (e) {
    e.preventDefault();
    postForm($(this), function (data) {
      $('#modalIncreaseProduct').modal('hide');
      alertSweetSuccess('Inventario actualizado. Cantidad actual: ' + data.quantity);
      reloadTable();
    });
  });
});
